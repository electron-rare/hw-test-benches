/*
 * Bench firmware for libopencm3 PR 1669 (IWDG period and LSI frequency).
 * Target: NUCLEO-F070RB (STM32F070RBT6).
 *
 * Each run arms the IWDG with iwdg_set_period_ms() and counts SysTick ticks
 * until the watchdog resets the chip. The running count lives in .noinit RAM
 * so it survives the reset. The next boot checks RCC_CSR.IWDGRSTF, stores the
 * result and starts the next run. Every IWDG reset also sets PINRSTF, because
 * internal reset sources drive NRST (RM0360 7.1); it is reported per run.
 *
 * The LSI is measured with TIM14 input capture (TI1 routed to MCO = LSI,
 * RM0360 7.2.11, 7.2.12 and 16.4.12) against the same reference clock as
 * SysTick, so the reference error cancels in measured/predicted ratios.
 *
 * Nothing is written to flash or to the option bytes.
 */
#include <stdbool.h>
#include <stdint.h>

#include <libopencm3/cm3/systick.h>
#include <libopencm3/stm32/flash.h>
#include <libopencm3/stm32/gpio.h>
#include <libopencm3/stm32/iwdg.h>
#include <libopencm3/stm32/rcc.h>
#include <libopencm3/stm32/timer.h>
#include <libopencm3/stm32/usart.h>

/* HSI and the ST-LINK MCO are both 8 MHz; no PLL, no prescaler. */
#define REF_HZ			8000000U
#define BAUD			115200U

/* TIM14_OR is not defined by libopencm3 (RM0360 16.4.12, offset 0x50). */
#define TIM14_OPTION		MMIO32(TIM14_BASE + 0x50)
#define TIM14_OPTION_TI1_MCO	0x3U

#define MAGIC			0x16690B0AU
#define STATE_IDLE		0U
#define STATE_ARMED		1U
#define STATE_ABORTED		2U
/* Inside iwdg_set_period_ms(): the watchdog may run, nothing is timed. */
#define STATE_CONFIGURING	3U

#define ERROR_SR_TIMEOUT	1U
#define ERROR_NO_RESET		2U
#define ERROR_CONFIG_RESET	3U
#define ERROR_LSI_STILL_ON	4U
#define ERROR_CLOCK_CHANGED	5U

/*
 * Deadlines, in SysTick ticks. SR normally clears within a few LSI cycles; the
 * shortest programmed period is 80 ms (64 ms with a 50 kHz LSI).
 */
#define SR_DEADLINE_TICKS	(REF_HZ / 50U)		/* 20 ms */
#define LSI_OFF_DEADLINE_TICKS	(REF_HZ / 100U)		/* 10 ms */

/* Reset flags that disqualify a run. PINRSTF alone never resumes either. */
#define CSR_FOREIGN_RESETS	(RCC_CSR_PORRSTF | RCC_CSR_SFTRSTF | \
				 RCC_CSR_WWDGRSTF | RCC_CSR_LPWRRSTF | \
				 RCC_CSR_OBLRSTF)

/* Give up if the watchdog has not fired after this long. */
#define NO_RESET_TICKS		(10U * REF_HZ)

#define LSI_CAPTURES		5000U
#define LSI_EDGES_PER_CAPTURE	8U

enum mode {
	/* Wait for PVU/RVU to clear, refresh, then time: programmed period. */
	MODE_REFRESHED,
	/* Time from the return of iwdg_set_period_ms(), no extra refresh. */
	MODE_LIBRARY,
};

static const uint16_t periods_ms[] = {
	100, 409, 410, 500, 512, 513, 1000, 2000
};

#define N_PERIODS	(sizeof(periods_ms) / sizeof(periods_ms[0]))
#define N_RUNS		(2U * N_PERIODS)

struct run {
	uint32_t ticks;
	/* Read just before iwdg_set_period_ms(). */
	uint32_t pr_start;
	uint32_t rlr_start;
	/* Read once IWDG_SR is clear after it. */
	uint32_t pr;
	uint32_t rlr;
	uint32_t sr_at_t0;
	uint32_t csr;
};

struct lsi {
	uint32_t ticks;
	uint32_t periods;
	uint32_t overcaptures;
};

struct state {
	uint32_t magic;
	uint32_t tag;
	uint32_t step;
	volatile uint32_t armed;
	volatile uint32_t ticks;
	struct run runs[N_RUNS];
	struct lsi lsi_before;
	struct lsi lsi_after;
	uint32_t clock_hse;
	uint32_t error;
	uint32_t session;
	/* Cold start counter, kept across sequences while RAM holds. */
	uint32_t seq;
	uint32_t seq_check;
};

static struct state st __attribute__((section(".noinit")));

static uint32_t crc;

/* CRC-32 (IEEE 802.3, reflected), same as zlib.crc32 on the host. */
static void crc_update(uint8_t byte)
{
	unsigned int bit;

	crc ^= byte;
	for (bit = 0; bit < 8U; bit++) {
		crc = (crc >> 1) ^ (0xedb88320U & (0U - (crc & 1U)));
	}
}

static void putch(char c)
{
	while (!(USART_ISR(USART2) & USART_ISR_TXE)) {
	}
	USART_TDR(USART2) = (uint8_t)c;
}

static void puts_(const char *s)
{
	while (*s) {
		if (*s == '\n') {
			putch('\r');
		}
		crc_update((uint8_t)*s);
		putch(*s++);
	}
}

static void put_u32(uint32_t v)
{
	char buf[11];
	unsigned int i = sizeof(buf) - 1;

	buf[i] = '\0';
	do {
		buf[--i] = (char)('0' + v % 10U);
		v /= 10U;
	} while (v && i);
	puts_(&buf[i]);
}

static void put_kv(const char *key, uint32_t v)
{
	puts_(key);
	puts_("=");
	put_u32(v);
}

static void uart_flush(void)
{
	while (!(USART_ISR(USART2) & USART_ISR_TC)) {
	}
}

static bool clock_wait_source(uint32_t sws)
{
	uint32_t n;

	for (n = 0; (RCC_CFGR & RCC_CFGR_SWS) != sws; n++) {
		if (n > 200000U) {
			return false;
		}
	}
	return true;
}

/*
 * Prefer the crystal-derived ST-LINK MCO on OSC_IN (UM1724 7.9.1). On any
 * failure the HSI is selected again; the caller reads SWS to know the result.
 */
static void clock_try_hse_bypass(void)
{
	uint32_t n;

	RCC_CR |= RCC_CR_HSEBYP;
	RCC_CR |= RCC_CR_HSEON;
	for (n = 0; !(RCC_CR & RCC_CR_HSERDY); n++) {
		if (n > 200000U) {
			RCC_CR &= ~RCC_CR_HSEON;
			return;
		}
	}

	RCC_CFGR = (RCC_CFGR & ~RCC_CFGR_SW) | RCC_CFGR_SW_HSE;
	if (!clock_wait_source(RCC_CFGR_SWS_HSE)) {
		RCC_CFGR = (RCC_CFGR & ~RCC_CFGR_SW) | RCC_CFGR_SW_HSI;
		if (clock_wait_source(RCC_CFGR_SWS_HSI)) {
			RCC_CR &= ~RCC_CR_HSEON;
		}
	}
}

/* PA2 = USART2_TX (AF1), wired to the ST-LINK virtual COM port. */
static void uart_setup(void)
{
	rcc_periph_clock_enable(RCC_GPIOA);
	rcc_periph_clock_enable(RCC_USART2);
	gpio_set_af(GPIOA, GPIO_AF1, GPIO2);
	gpio_mode_setup(GPIOA, GPIO_MODE_AF, GPIO_PUPD_NONE, GPIO2);

	USART_BRR(USART2) = (REF_HZ + BAUD / 2U) / BAUD;
	USART_CR1(USART2) = USART_CR1_TE | USART_CR1_UE;
}

static void systick_setup(void)
{
	STK_RVR = STK_RVR_RELOAD;
	STK_CVR = 0;
	STK_CSR = STK_CSR_CLKSOURCE_AHB | STK_CSR_ENABLE;
}

static bool tim14_wait_capture(void)
{
	uint32_t n;

	for (n = 0; !(TIM_SR(TIM14) & TIM_SR_CC1IF); n++) {
		if (n > 100000U) {
			return false;
		}
	}
	return true;
}

/* Count reference ticks over LSI_CAPTURES * 8 LSI periods (about 1 s). */
static void lsi_measure(struct lsi *out)
{
	uint32_t n, ticks = 0, good = 0, over = 0, ready;
	uint16_t prev = 0, now;
	bool have_prev = false;

	out->ticks = 0;
	out->periods = 0;
	out->overcaptures = 0;

	RCC_CSR |= RCC_CSR_LSION;
	for (ready = 0; !(RCC_CSR & RCC_CSR_LSIRDY); ready++) {
		if (ready > 100000U) {
			return;
		}
	}

	/* MCO = LSI, internal use only: PA8 is left in its reset state. */
	RCC_CFGR = (RCC_CFGR & ~((RCC_CFGR_MCO_MASK << RCC_CFGR_MCO_SHIFT) |
				 RCC_CFGR_MCOPRE)) |
		   ((uint32_t)RCC_CFGR_MCO_LSI << RCC_CFGR_MCO_SHIFT);

	rcc_periph_clock_enable(RCC_TIM14);
	TIM_CR1(TIM14) = 0;
	TIM14_OPTION = TIM14_OPTION_TI1_MCO;
	TIM_PSC(TIM14) = 0;
	TIM_ARR(TIM14) = 0xffff;
	TIM_CCMR1(TIM14) = TIM_CCMR1_CC1S_IN_TI1 | TIM_CCMR1_IC1PSC_8;
	TIM_CCER(TIM14) = TIM_CCER_CC1E;
	TIM_EGR(TIM14) = TIM_EGR_UG;
	TIM_SR(TIM14) = 0;
	TIM_CR1(TIM14) = TIM_CR1_CEN;

	/* Bounded so that a broken input cannot hang the bench. */
	for (n = 0; good < LSI_CAPTURES && n < 2U * LSI_CAPTURES; n++) {
		if (!tim14_wait_capture()) {
			break;
		}
		now = (uint16_t)TIM_CCR1(TIM14);
		if (TIM_SR(TIM14) & TIM_SR_CC1OF) {
			TIM_SR(TIM14) = ~TIM_SR_CC1OF;
			over++;
			have_prev = false;
			continue;
		}
		/* The first few captures are discarded. */
		if (have_prev && n > 2U) {
			ticks += (uint16_t)(now - prev);
			good++;
		}
		prev = now;
		have_prev = true;
	}

	TIM_CR1(TIM14) = 0;
	RCC_CFGR &= ~(RCC_CFGR_MCO_MASK << RCC_CFGR_MCO_SHIFT);
	/* No effect if the IWDG runs: it forces the LSI on. */
	RCC_CSR &= ~RCC_CSR_LSION;

	out->ticks = ticks;
	out->periods = good * LSI_EDGES_PER_CAPTURE;
	out->overcaptures = over;
}

static void delay_3s(void)
{
	uint32_t i;

	for (i = 0; i < 3U; i++) {
		uint32_t last = STK_CVR, acc = 0, now;

		while (acc < REF_HZ) {
			now = STK_CVR;
			acc += (last - now) & STK_CVR_CURRENT;
			last = now;
		}
	}
}

static void print_error(void)
{
	static const char *const names[] = {
		[ERROR_SR_TIMEOUT] = "ERROR=SR_TIMEOUT",
		[ERROR_NO_RESET] = "ERROR=NO_RESET",
		[ERROR_CONFIG_RESET] = "ERROR=CONFIG_RESET",
		[ERROR_LSI_STILL_ON] = "ERROR=LSI_STILL_ON",
		[ERROR_CLOCK_CHANGED] = "ERROR=CLOCK_CHANGED",
	};

	puts_(st.error >= ERROR_SR_TIMEOUT && st.error <= ERROR_CLOCK_CHANGED ?
	      names[st.error] : "ERROR=UNKNOWN");
	put_kv(" RUN", st.step);
	put_kv(" SESSION", st.session);
	puts_("\n");
}

/*
 * Invalidate the sequence. A running watchdog is left to expire; the next boot
 * sees STATE_ABORTED, never arms it again and so stays easy to reflash.
 */
static void __attribute__((noreturn)) abort_sequence(uint32_t error)
{
	st.error = error;
	st.armed = STATE_ABORTED;
	for (;;) {
		print_error();
		delay_3s();
	}
}

/* The LSI must be stopped, so that every run starts the watchdog alike. */
static void lsi_require_off(void)
{
	uint32_t last, now, acc = 0;

	RCC_CSR &= ~RCC_CSR_LSION;
	last = STK_CVR;
	while (RCC_CSR & RCC_CSR_LSIRDY) {
		now = STK_CVR;
		acc += (last - now) & STK_CVR_CURRENT;
		last = now;
		if (acc > LSI_OFF_DEADLINE_TICKS) {
			abort_sequence(ERROR_LSI_STILL_ON);
		}
	}
}

/* Arm the watchdog and count until it resets the chip. Never returns. */
static void __attribute__((noreturn)) run_step(uint32_t step)
{
	const uint32_t period = periods_ms[step % N_PERIODS];
	const enum mode mode = step < N_PERIODS ? MODE_REFRESHED : MODE_LIBRARY;
	struct run *r = &st.runs[step];
	uint32_t last, now, acc = 0;
	bool recorded = false;

	r->ticks = 0;
	r->pr = 0xffffffffU;
	r->rlr = 0xffffffffU;
	r->sr_at_t0 = 0xffffffffU;
	r->pr_start = IWDG_PR;
	r->rlr_start = IWDG_RLR;
	st.ticks = 0;
	lsi_require_off();

	/* The library starts the watchdog before its unbounded busy waits. */
	st.armed = STATE_CONFIGURING;
	__asm__ volatile("" ::: "memory");
	iwdg_set_period_ms(period);

	if (mode == MODE_REFRESHED) {
		/* Never time a reload that is not confirmed. */
		last = STK_CVR;
		while (IWDG_SR) {
			now = STK_CVR;
			acc += (last - now) & STK_CVR_CURRENT;
			last = now;
			if (acc > SR_DEADLINE_TICKS) {
				abort_sequence(ERROR_SR_TIMEOUT);
			}
		}
		iwdg_reset();
		acc = 0;
	}
	last = STK_CVR;
	st.armed = STATE_ARMED;
	r->sr_at_t0 = IWDG_SR;
	/* Stores before a loop ended by a reset must reach the RAM. */
	__asm__ volatile("" ::: "memory");

	for (;;) {
		now = STK_CVR;
		acc += (last - now) & STK_CVR_CURRENT;
		last = now;
		st.ticks = acc;

		/* PR and RLR read back valid only once SR is clear. */
		if (!recorded && !IWDG_SR) {
			r->pr = IWDG_PR;
			r->rlr = IWDG_RLR;
			recorded = true;
			__asm__ volatile("" ::: "memory");
		}
		if (acc > NO_RESET_TICKS) {
			abort_sequence(ERROR_NO_RESET);
		}
	}
}

static void put_lsi(const char *prefix, const struct lsi *l)
{
	puts_(prefix);
	put_kv("_TICKS", l->ticks);
	puts_("\n");
	puts_(prefix);
	put_kv("_PERIODS", l->periods);
	puts_("\n");
	puts_(prefix);
	put_kv("_OVERCAP", l->overcaptures);
	puts_("\n");
}

static void print_header(void)
{
	put_kv("SESSION", st.session);
	puts_("\n");
	puts_("SRC_SHA=" BENCH_SRC_SHA "\n");
	puts_("VARIANT=" BENCH_VARIANT "\n");
	puts_("LIB_SHA=" BENCH_LIB_SHA "\n");
#ifdef LSI_FREQUENCY
	put_kv("HDR_LSI_FREQUENCY", LSI_FREQUENCY);
	puts_("\n");
#else
	puts_("HDR_LSI_FREQUENCY=none\n");
#endif
	puts_(st.clock_hse ? "CLOCK=HSE_BYPASS\n" : "CLOCK=HSI\n");
	put_kv("REF_HZ", REF_HZ);
	puts_("\n");
}

static void print_report(void)
{
	uint32_t i, sum;

	crc = 0xffffffffU;
	puts_("BEGIN=IWDG1669\n");
	print_header();
	put_kv("FLASH_OBR", FLASH_OBR);
	puts_("\n");
	put_lsi("LSI_BEFORE", &st.lsi_before);
	put_lsi("LSI_AFTER", &st.lsi_after);
	put_kv("RUNS", N_RUNS);
	puts_("\n");
	for (i = 0; i < N_RUNS; i++) {
		const struct run *r = &st.runs[i];

		put_kv("RUN", i);
		put_kv(" REQ_MS", periods_ms[i % N_PERIODS]);
		puts_(i < N_PERIODS ? " MODE=REFRESHED" : " MODE=LIBRARY");
		put_kv(" PR_START", r->pr_start);
		put_kv(" RLR_START", r->rlr_start);
		put_kv(" PR", r->pr);
		put_kv(" RLR", r->rlr);
		put_kv(" SR_T0", r->sr_at_t0);
		put_kv(" TICKS", r->ticks);
		put_kv(" CSR", r->csr);
		put_kv(" PINRSTF", (r->csr & RCC_CSR_PINRSTF) ? 1U : 0U);
		puts_("\n");
	}
	/* CRC of everything above, carriage returns excluded. */
	sum = ~crc;
	put_kv("CRC", sum);
	puts_("\nEND=OK\n");
}

/* FNV-1a over the variant and SHA: stale RAM from another build is ignored. */
static uint32_t build_tag(void)
{
	const char *s = BENCH_VARIANT BENCH_LIB_SHA BENCH_SRC_SHA;
	uint32_t h = 2166136261U;

	while (*s) {
		h = (h ^ (uint8_t)*s++) * 16777619U;
	}
	return h;
}

static uint32_t mix(uint32_t h, uint32_t v)
{
	unsigned int i;

	for (i = 0; i < 4U; i++) {
		h = (h ^ ((v >> (8U * i)) & 0xffU)) * 16777619U;
	}
	return h;
}

/* A new identifier for each cold start of the sequence. */
static uint32_t new_session(void)
{
	/* Garbage after power-on is fine as a starting point. */
	st.seq = st.seq_check == ~st.seq ? st.seq + 1U : st.seq ^ STK_CVR;
	st.seq_check = ~st.seq;

	return mix(mix(mix(2166136261U, st.seq), st.lsi_before.ticks), STK_CVR);
}

int main(void)
{
	const uint32_t csr = RCC_CSR;
	uint32_t i, sws;
	bool hse, ours, resumed;

	RCC_CSR |= RCC_CSR_RMVF;

	clock_try_hse_bypass();
	uart_setup();
	systick_setup();

	sws = RCC_CFGR & RCC_CFGR_SWS;
	if (sws != RCC_CFGR_SWS_HSE && sws != RCC_CFGR_SWS_HSI) {
		for (;;) {
			puts_("ERROR=CLOCK_SOURCE\n");
			delay_3s();
		}
	}
	hse = sws == RCC_CFGR_SWS_HSE;

	/*
	 * With the hardware watchdog option the IWDG is already running at
	 * reset and the bench would be meaningless. Read-only check.
	 */
	if (!(FLASH_OBR & FLASH_OBR_WDG_SW)) {
		for (;;) {
			puts_("ERROR=HARDWARE_WATCHDOG\n");
			for (i = 0; i < 100000U; i++) {
				iwdg_reset();
			}
		}
	}

	ours = st.magic == MAGIC && st.tag == build_tag() &&
	       st.step < N_RUNS && (csr & RCC_CSR_IWDGRSTF) &&
	       !(csr & CSR_FOREIGN_RESETS);

	if (ours && st.armed == STATE_ABORTED) {
		for (;;) {
			print_error();
			delay_3s();
		}
	}
	/* Both are terminal: restarting here could loop for ever. */
	if (ours && st.armed == STATE_CONFIGURING) {
		abort_sequence(ERROR_CONFIG_RESET);
	}
	if (ours && st.armed == STATE_ARMED && st.clock_hse != (uint32_t)hse) {
		abort_sequence(ERROR_CLOCK_CHANGED);
	}

	resumed = ours && st.armed == STATE_ARMED;

	if (resumed) {
		st.runs[st.step].ticks = st.ticks;
		st.runs[st.step].csr = csr;
		st.armed = STATE_IDLE;

		put_kv("DONE_RUN", st.step);
		put_kv(" TICKS", st.ticks);
		put_kv(" SESSION", st.session);
		puts_("\n");
		st.step++;
	} else {
		st.magic = 0;
		st.tag = build_tag();
		st.step = 0;
		st.armed = STATE_IDLE;
		st.clock_hse = hse;
		st.error = 0;
		for (i = 0; i < N_RUNS; i++) {
			st.runs[i] = (struct run){ 0 };
		}
		st.lsi_after = (struct lsi){ 0, 0, 0 };

		lsi_measure(&st.lsi_before);
		st.session = new_session();

		put_kv("\nSTART=IWDG1669 SESSION", st.session);
		puts_("\n");
		print_header();
		put_kv("BOOT_CSR", csr);
		puts_("\n");
		put_lsi("LSI_BEFORE", &st.lsi_before);
		st.magic = MAGIC;
	}

	if (st.step < N_RUNS) {
		put_kv("ARM_RUN", st.step);
		puts_("\n");
		uart_flush();
		run_step(st.step);
	}

	/* All runs done: the IWDG is not running on this boot. */
	lsi_measure(&st.lsi_after);
	for (;;) {
		print_report();
		/* About 3 s between reports. */
		delay_3s();
	}
}
