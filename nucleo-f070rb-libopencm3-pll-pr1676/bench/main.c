/*
 * Bench firmware for libopencm3 PR 1676 (rcc_osc_off(RCC_PLL) on STM32F0).
 * Target: NUCLEO-F070RB (STM32F070RBT6).
 *
 * Each case puts the PLL in a known state by direct register writes, calls
 * the library function rcc_osc_off(RCC_PLL) and records RCC_CR and RCC_CFGR
 * before the call, on return and after a bounded wait. The function returns
 * nothing: the registers and the resulting system clock are its only effects.
 *
 * All cases run once after reset, with nothing printed while the PLL drives
 * the system clock. The report is then repeated on the reference clock.
 *
 * References are to RM0360 Rev 5: PLL configuration 7.2.3, system clock
 * selection 7.2.6, RCC_CR 7.4.1 ("PLLON cannot be reset if the PLL clock is
 * used as system clock or is selected to become the system clock"), RCC_CFGR
 * 7.4.2, TIM14 clock measurement 7.2.12 and TIM14_OR 16.4.12.
 *
 * Nothing is written to flash or to the option bytes, no watchdog is used and
 * no pin other than USART2_TX is configured.
 */
#include <stdbool.h>
#include <stdint.h>

#include <libopencm3/stm32/dbgmcu.h>
#include <libopencm3/stm32/flash.h>
#include <libopencm3/stm32/gpio.h>
#include <libopencm3/stm32/rcc.h>
#include <libopencm3/stm32/timer.h>
#include <libopencm3/stm32/usart.h>
#include <libopencm3/cm3/systick.h>

/* HSI and the ST-LINK MCO are both 8 MHz. */
#define REF_HZ			8000000U
#define BAUD			115200U

/* TIM14_OR is not defined by libopencm3 (RM0360 16.4.12, offset 0x50). */
#define TIM14_OPTION		MMIO32(TIM14_BASE + 0x50)
#define TIM14_OPTION_TI1_MCO	0x3U

/* Every case configures HSI/2 * 6 = 24 MHz; RECONFIG asks for * 12. */
#define PLL_HZ_MUL6		24000000U

/* Deadline of every wait, in milliseconds. */
#define WAIT_MS			10U

/* MCO = reference / 32 = 250 kHz, captured every 8 edges. */
#define FREQ_CAPTURES		1000U
#define FREQ_EDGES_PER_CAPTURE	8U

enum case_id {
	CASE_NEVER_STARTED,
	CASE_FREE,
	CASE_OFF_TWICE,
	CASE_RECONFIG,
	CASE_SYSCLK,
	CASE_PENDING,
	N_CASES
};

/* Result of cleanup(): where it stopped. */
enum clean_status {
	CLEAN_OK,
	CLEAN_SOURCE,	/* SWS did not return to the reference: PLLON untouched. */
	CLEAN_PLLRDY	/* PLLON cleared, PLLRDY still set. */
};

static const char *const case_names[N_CASES] = {
	"NEVER_STARTED", "FREE", "OFF_TWICE", "RECONFIG", "SYSCLK", "PENDING"
};

struct record {
	/* The starting state asked by the case was reached. */
	uint32_t setup_ok;
	/* PENDING only: the PLL had already locked at the last sample. */
	uint32_t early_lock;
	/* HCLK while the call was timed, nominal. */
	uint32_t hclk_hz;
	/* Before the call, on return, after the bounded wait. */
	uint32_t cr0, cfgr0;
	uint32_t cr1, cfgr1;
	uint32_t cr2, cfgr2;
	/* SysTick ticks from before the call: to the return, to the wait end. */
	uint32_t call_ticks;
	uint32_t wait_ticks;
	uint32_t timeout;
	/* RECONFIG only: RCC_CFGR after asking for MUL12, PLL ready flag. */
	uint32_t cfgr_set;
	uint32_t relock_ok;
	/* RCC_CFGR.SWS = PLL reached, and the clock measured then. */
	uint32_t on_pll;
	uint32_t freq_ticks;
	uint32_t freq_periods;
	/* After the cleanup which brings the reference clock back. */
	uint32_t cr_end, cfgr_end;
	/* enum clean_status of that cleanup. */
	uint32_t clean;
};

static struct record records[N_CASES];

/* Cold start counter, kept while RAM holds. */
static uint32_t seq __attribute__((section(".noinit")));
static uint32_t seq_check __attribute__((section(".noinit")));

static uint32_t session;
static uint32_t crc;
/* SW and SWS value of the reference clock selected at boot. */
static uint32_t ref_sw, ref_sws;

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

/* SysTick counts down on 24 bits; every timed span is far shorter. */
static uint32_t elapsed_since(uint32_t t0)
{
	return (t0 - STK_CVR) & STK_CVR_CURRENT;
}

/* Wait at most WAIT_MS for (RCC_CR & mask) == value. */
static bool wait_cr(uint32_t mask, uint32_t value, uint32_t hclk_hz)
{
	const uint32_t t0 = STK_CVR;

	while ((RCC_CR & mask) != value) {
		if (elapsed_since(t0) > hclk_hz / 1000U * WAIT_MS) {
			return false;
		}
	}
	return true;
}

/*
 * Back to the reference clock, PLL stopped. Direct register writes, so that
 * both variants are cleaned up alike whatever the library does. PLLON is only
 * cleared once SWS confirms that the PLL is no longer the system clock.
 */
static enum clean_status cleanup(void)
{
	RCC_CFGR = (RCC_CFGR & ~RCC_CFGR_SW) | ref_sw;
	if (!clock_wait_source(ref_sws)) {
		return CLEAN_SOURCE;
	}
	RCC_CR &= ~RCC_CR_PLLON;
	if (!wait_cr(RCC_CR_PLLRDY, 0, REF_HZ)) {
		return CLEAN_PLLRDY;
	}
	return CLEAN_OK;
}

/* PLL off, then configured for HSI/2 * 6, not started. */
static bool pll_configure(void)
{
	if (cleanup() != CLEAN_OK) {
		return false;
	}
	rcc_set_pll_source(RCC_CFGR_PLLSRC_HSI_CLK_DIV2);
	rcc_set_pll_multiplication_factor(RCC_CFGR_PLLMUL_MUL6);
	return true;
}

/* PLL off, then configured and started. */
static bool pll_prepare(void)
{
	if (!pll_configure()) {
		return false;
	}
	rcc_osc_on(RCC_PLL);
	return true;
}

static bool pll_start_free(void)
{
	return pll_prepare() && wait_cr(RCC_CR_PLLRDY, RCC_CR_PLLRDY, REF_HZ);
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

/*
 * Count timer clocks (= HCLK, APB prescaler 1) over FREQ_CAPTURES * 8 periods
 * of the reference oscillator divided by 32. The MCO stays internal: PA8 is
 * left in its reset state.
 */
static void freq_measure(struct record *r)
{
	const uint32_t mco = ref_sws == RCC_CFGR_SWS_HSE ? RCC_CFGR_MCO_HSE
							 : RCC_CFGR_MCO_HSI;
	uint32_t n, ticks = 0, good = 0;
	uint16_t prev = 0, now;
	bool have_prev = false;

	RCC_CFGR = (RCC_CFGR & ~((RCC_CFGR_MCO_MASK << RCC_CFGR_MCO_SHIFT) |
				 RCC_CFGR_MCOPRE)) |
		   (mco << RCC_CFGR_MCO_SHIFT) | RCC_CFGR_MCOPRE_DIV32;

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
	for (n = 0; good < FREQ_CAPTURES && n < 2U * FREQ_CAPTURES; n++) {
		if (!tim14_wait_capture()) {
			break;
		}
		now = (uint16_t)TIM_CCR1(TIM14);
		if (TIM_SR(TIM14) & TIM_SR_CC1OF) {
			TIM_SR(TIM14) = ~TIM_SR_CC1OF;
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
	RCC_CFGR &= ~((RCC_CFGR_MCO_MASK << RCC_CFGR_MCO_SHIFT) |
		      RCC_CFGR_MCOPRE);

	r->freq_ticks = ticks;
	r->freq_periods = good * FREQ_EDGES_PER_CAPTURE;
}

/*
 * The call under test, between two snapshots. The deadline, in SysTick ticks,
 * is computed by the caller (PENDING: before the PLL is requested) and RCC_CR
 * is sampled last, to keep the last sample close to the call.
 */
static void call_under_test(struct record *r, enum case_id id,
			    uint32_t deadline)
{
	uint32_t t0;

	r->cfgr0 = RCC_CFGR;
	r->cr0 = RCC_CR;

	t0 = STK_CVR;
	rcc_osc_off(RCC_PLL);
	r->call_ticks = elapsed_since(t0);
	r->cr1 = RCC_CR;
	r->cfgr1 = RCC_CFGR;

	/*
	 * PENDING: the PLL is still locking, so wait for the pending clock
	 * switch. Otherwise wait for PLLRDY to fall.
	 */
	while (id == CASE_PENDING ?
	       (RCC_CFGR & RCC_CFGR_SWS) != RCC_CFGR_SWS_PLL :
	       (RCC_CR & RCC_CR_PLLRDY) != 0U) {
		if (elapsed_since(t0) > deadline) {
			r->timeout = 1;
			break;
		}
	}
	r->wait_ticks = elapsed_since(t0);
	r->cr2 = RCC_CR;
	r->cfgr2 = RCC_CFGR;
}

/* RM0360 7.2.3 steps 3 to 5, through the library, then use the result. */
static void reconfigure(struct record *r)
{
	rcc_set_pll_multiplication_factor(RCC_CFGR_PLLMUL_MUL12);
	r->cfgr_set = RCC_CFGR;
	rcc_osc_on(RCC_PLL);
	r->relock_ok = wait_cr(RCC_CR_PLLRDY, RCC_CR_PLLRDY, REF_HZ);
	if (r->relock_ok) {
		rcc_set_sysclk_source(RCC_PLL);
		r->on_pll = clock_wait_source(RCC_CFGR_SWS_PLL);
	}
	if (r->on_pll) {
		freq_measure(r);
	}
}

static void run_case(enum case_id id)
{
	struct record *r = &records[id];
	uint32_t deadline = REF_HZ / 1000U * WAIT_MS;

	r->hclk_hz = REF_HZ;

	switch (id) {
	case CASE_NEVER_STARTED:
		/* Must run first: the PLL is as the reset left it. */
		r->setup_ok = !(RCC_CR & (RCC_CR_PLLON | RCC_CR_PLLRDY));
		break;
	case CASE_FREE:
	case CASE_RECONFIG:
		r->setup_ok = pll_start_free();
		break;
	case CASE_OFF_TWICE:
		r->setup_ok = pll_start_free();
		rcc_osc_off(RCC_PLL);
		/* Times out when the call does nothing; that is a result. */
		(void)wait_cr(RCC_CR_PLLRDY, 0, REF_HZ);
		break;
	case CASE_SYSCLK:
		r->setup_ok = pll_start_free();
		if (r->setup_ok) {
			rcc_set_sysclk_source(RCC_PLL);
			r->setup_ok = clock_wait_source(RCC_CFGR_SWS_PLL);
		}
		r->hclk_hz = r->setup_ok ? PLL_HZ_MUL6 : REF_HZ;
		deadline = r->hclk_hz / 1000U * WAIT_MS;
		break;
	case CASE_PENDING:
		/* Select the PLL before it is ready (RM0360 7.2.6). */
		r->setup_ok = pll_configure();
		if (r->setup_ok) {
			rcc_osc_on(RCC_PLL);
			rcc_set_sysclk_source(RCC_PLL);
		}
		break;
	case N_CASES:
		return;
	}

	call_under_test(r, id, deadline);
	if (id == CASE_PENDING) {
		r->early_lock = (r->cr0 & RCC_CR_PLLRDY) != 0U;
	}

	if (id == CASE_RECONFIG) {
		reconfigure(r);
	} else if (id == CASE_SYSCLK || id == CASE_PENDING) {
		r->on_pll = (RCC_CFGR & RCC_CFGR_SWS) == RCC_CFGR_SWS_PLL;
		if (r->on_pll) {
			freq_measure(r);
		}
	}

	r->clean = cleanup();
	r->cr_end = RCC_CR;
	r->cfgr_end = RCC_CFGR;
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

static void print_header(void)
{
	put_kv("SESSION", session);
	puts_("\n");
	puts_("SRC_SHA=" BENCH_SRC_SHA "\n");
	puts_("VARIANT=" BENCH_VARIANT "\n");
	puts_("LIB_SHA=" BENCH_LIB_SHA "\n");
	puts_(ref_sws == RCC_CFGR_SWS_HSE ? "CLOCK=HSE_BYPASS\n"
					  : "CLOCK=HSI\n");
	put_kv("REF_HZ", REF_HZ);
	puts_("\n");
}

static void print_record(uint32_t i)
{
	const struct record *r = &records[i];

	put_kv("CASE", i);
	puts_(" NAME=");
	puts_(case_names[i]);
	put_kv(" SETUP_OK", r->setup_ok);
	put_kv(" EARLY_LOCK", r->early_lock);
	put_kv(" HCLK_HZ", r->hclk_hz);
	put_kv(" CR0", r->cr0);
	put_kv(" CFGR0", r->cfgr0);
	put_kv(" CR1", r->cr1);
	put_kv(" CFGR1", r->cfgr1);
	put_kv(" CR2", r->cr2);
	put_kv(" CFGR2", r->cfgr2);
	put_kv(" CALL_TICKS", r->call_ticks);
	put_kv(" WAIT_TICKS", r->wait_ticks);
	put_kv(" TIMEOUT", r->timeout);
	put_kv(" CFGR_SET", r->cfgr_set);
	put_kv(" RELOCK_OK", r->relock_ok);
	put_kv(" ON_PLL", r->on_pll);
	put_kv(" FREQ_TICKS", r->freq_ticks);
	put_kv(" FREQ_PERIODS", r->freq_periods);
	put_kv(" CR_END", r->cr_end);
	put_kv(" CFGR_END", r->cfgr_end);
	put_kv(" CLEAN", r->clean);
	puts_("\n");
}

static void print_report(void)
{
	uint32_t i, sum;

	crc = 0xffffffffU;
	puts_("BEGIN=PLL1676\n");
	print_header();
	put_kv("FLASH_OBR", FLASH_OBR);
	puts_("\n");
	/*
	 * Device and revision identifier, only read, raw: address from
	 * stm32/f0/memorymap.h:86 and stm32/dbgmcu.h:29, DEV_ID and REV_ID
	 * masks at dbgmcu.h:37-38 (applied by the host).
	 */
	put_kv("DBGMCU_IDCODE", DBGMCU_IDCODE);
	puts_("\n");
	put_kv("CASES", N_CASES);
	puts_("\n");
	for (i = 0; i < N_CASES; i++) {
		print_record(i);
	}
	/* CRC of everything above, carriage returns excluded. */
	sum = ~crc;
	put_kv("CRC", sum);
	puts_("\nEND=OK\n");
}

/* A new identifier for each cold start. */
static uint32_t new_session(void)
{
	uint32_t h = 2166136261U;
	unsigned int i;

	/* Garbage after power-on is fine as a starting point. */
	seq = seq_check == ~seq ? seq + 1U : seq ^ STK_CVR;
	seq_check = ~seq;

	for (i = 0; i < 4U; i++) {
		h = (h ^ ((seq >> (8U * i)) & 0xffU)) * 16777619U;
	}
	return (h ^ STK_CVR) * 16777619U;
}

int main(void)
{
	uint32_t i;

	clock_try_hse_bypass();
	uart_setup();
	systick_setup();

	/*
	 * Clock of the DBGMCU, for DBGMCU_IDCODE in the report:
	 * RCC_APB2ENR bit 22 (stm32/f0/rcc.h:54 and :277).
	 */
	RCC_APB2ENR |= RCC_APB2ENR_DBGMCUEN;

	ref_sws = RCC_CFGR & RCC_CFGR_SWS;
	if (ref_sws != RCC_CFGR_SWS_HSE && ref_sws != RCC_CFGR_SWS_HSI) {
		for (;;) {
			puts_("ERROR=CLOCK_SOURCE\n");
			delay_3s();
		}
	}
	ref_sw = ref_sws == RCC_CFGR_SWS_HSE ? RCC_CFGR_SW_HSE
					     : RCC_CFGR_SW_HSI;

	/* Safe for every clock used here, up to 48 MHz (RM0360 3.5.1). */
	flash_prefetch_enable();
	flash_set_ws(FLASH_ACR_LATENCY_024_048MHZ);

	for (i = 0; i < N_CASES; i++) {
		run_case((enum case_id)i);
	}

	/* The report needs the reference clock for the baud rate. */
	if ((RCC_CFGR & RCC_CFGR_SWS) != ref_sws) {
		/* HCLK unknown: nothing readable can be sent. */
		for (;;) {
		}
	}

	session = new_session();
	put_kv("\nSTART=PLL1676 SESSION", session);
	puts_("\n");
	for (;;) {
		print_report();
		/* About 3 s between reports. */
		delay_3s();
	}
}
