/*
 * macOS probe for a Teensy (VID 0x16C0).
 *   teensy_probe desc             configuration descriptor, current
 *                                 alternate setting and Group Terminal
 *                                 Blocks of each MIDIStreaming interface
 *   teensy_probe midi             CoreMIDI devices and endpoints
 *   teensy_probe listen SECONDS [send GROUPS|seq5|seqd|rc|rz]
 *                                 print received UMP words as "rx@N", N being
 *                                 the source they came from, after first
 *                                 sending what the action asks for
 * "desc" and "midi" only read: the USB device is never opened or seized and
 * no SET_* request is issued. "listen" with an action transmits MIDI to the
 * device; rc and rz make the bench sketch detach and re-attach USB.
 * listen refuses to run unless exactly one Teensy MIDI device is online.
 * Exit codes: 0 ok, 1 nothing found, 2 system error, 3 ambiguous.
 *
 * Build: clang -Wall -Wextra -o build/teensy_probe teensy_probe.c \
 *   -framework IOKit -framework CoreFoundation -framework CoreMIDI
 */
#include <CoreFoundation/CoreFoundation.h>
#include <CoreMIDI/CoreMIDI.h>
#include <IOKit/IOCFPlugIn.h>
#include <IOKit/IOKitLib.h>
#include <IOKit/usb/IOUSBLib.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

static void hexline(const char *tag, int ifnum, const uint8_t *p, size_t n)
{
	printf("%s %d ", tag, ifnum);
	for (size_t i = 0; i < n; i++) printf("%02x", p[i]);
	printf("\n");
}

static IOReturn control_in(IOUSBDeviceInterface182 **dev, uint8_t request,
	uint16_t value, uint16_t index, void *buf, uint16_t len, uint32_t *done)
{
	IOUSBDevRequestTO rq = {0};
	rq.noDataTimeout = 1000; /* ms */
	rq.completionTimeout = 2000;
	rq.bmRequestType = 0x81; /* device to host, standard, interface */
	rq.bRequest = request;
	rq.wValue = value;
	rq.wIndex = index;
	rq.wLength = len;
	rq.pData = buf;
	IOReturn r = (*dev)->DeviceRequestTO(dev, &rq);
	*done = rq.wLenDone;
	return r;
}

static void probe_device(io_service_t service, unsigned pid, unsigned bcd,
	unsigned location)
{
	IOCFPlugInInterface **plugin = NULL;
	IOUSBDeviceInterface182 **dev = NULL;
	SInt32 score = 0;
	kern_return_t kr = IOCreatePlugInInterfaceForService(service,
		kIOUSBDeviceUserClientTypeID, kIOCFPlugInInterfaceID, &plugin, &score);
	if (kr != KERN_SUCCESS || !plugin) {
		printf("error plugin 0x%08x\n", kr);
		return;
	}
	HRESULT hr = (*plugin)->QueryInterface(plugin,
		CFUUIDGetUUIDBytes(kIOUSBDeviceInterfaceID182), (LPVOID *)&dev);
	(*plugin)->Release(plugin);
	if (hr || !dev) {
		printf("error interface 0x%08x\n", (unsigned)hr);
		return;
	}
	printf("device 0x%04x 0x%04x 0x%08x\n", pid, bcd, location);
	IOUSBConfigurationDescriptorPtr cfg = NULL;
	IOReturn r = (*dev)->GetConfigurationDescriptorPtr(dev, 0, &cfg);
	if (r != kIOReturnSuccess || !cfg) {
		printf("error config 0x%08x\n", r);
		(*dev)->Release(dev);
		return;
	}
	const uint8_t *p = (const uint8_t *)cfg;
	size_t total = (size_t)p[2] | ((size_t)p[3] << 8);
	hexline("config", 0, p, total);
	for (size_t i = 0; i + 9 <= total && p[i] >= 2; i += p[i]) {
		/* interface, alt 0, class Audio, subclass MIDIStreaming */
		if (p[i + 1] != 4 || p[i + 3] != 0 || p[i + 5] != 1 || p[i + 6] != 3)
			continue;
		int ifnum = p[i + 2];
		uint8_t buf[1024];
		uint32_t done = 0;
		r = control_in(dev, 10 /* GET_INTERFACE */, 0, ifnum, buf, 1, &done);
		if (r == kIOReturnSuccess && done == 1) printf("alt %d %u\n", ifnum, buf[0]);
		else printf("error get_interface %d 0x%08x\n", ifnum, r);
		done = 0;
		r = control_in(dev, 6 /* GET_DESCRIPTOR */, 0x2600, ifnum, buf,
			sizeof(buf), &done);
		if (r == kIOReturnSuccess && done <= sizeof(buf)) hexline("gtb", ifnum, buf, done);
		else printf("error gtb %d 0x%08x\n", ifnum, r);
	}
	(*dev)->Release(dev);
}

static int number(io_service_t s, CFStringRef key)
{
	int v = 0;
	CFNumberRef n = IORegistryEntryCreateCFProperty(s, key, NULL, 0);
	if (n) {
		CFNumberGetValue(n, kCFNumberIntType, &v);
		CFRelease(n);
	}
	return v;
}

static int cmd_desc(void)
{
	io_iterator_t it = 0;
	int found = 0;
	if (IOServiceGetMatchingServices(kIOMainPortDefault,
			IOServiceMatching("IOUSBHostDevice"), &it) != KERN_SUCCESS)
		return 2;
	io_service_t s;
	while ((s = IOIteratorNext(it))) {
		int vid = number(s, CFSTR("idVendor"));
		if (vid == 0x16C0) {
			found++;
			probe_device(s, (unsigned)number(s, CFSTR("idProduct")),
				(unsigned)number(s, CFSTR("bcdDevice")),
				(unsigned)number(s, CFSTR("locationID")));
		}
		IOObjectRelease(s);
	}
	IOObjectRelease(it);
	if (!found) printf("error no device with VID 0x16c0\n");
	return found ? 0 : 1;
}

static void prop_string(MIDIObjectRef obj, CFStringRef key, char *out, size_t n)
{
	CFStringRef s = NULL;
	out[0] = 0;
	if (MIDIObjectGetStringProperty(obj, key, &s) == noErr && s) {
		CFStringGetCString(s, out, (CFIndex)n, kCFStringEncodingUTF8);
		CFRelease(s);
	}
}

static SInt32 prop_int(MIDIObjectRef obj, CFStringRef key)
{
	SInt32 v = -1;
	if (MIDIObjectGetIntegerProperty(obj, key, &v) != noErr) return -1;
	return v;
}

static int is_teensy(MIDIDeviceRef d)
{
	char name[256], maker[256];
	prop_string(d, kMIDIPropertyName, name, sizeof(name));
	prop_string(d, kMIDIPropertyManufacturer, maker, sizeof(maker));
	return strstr(name, "Teensy") || strstr(maker, "Teensy");
}

static void print_endpoint(const char *kind, MIDIEndpointRef e)
{
	char name[256];
	prop_string(e, kMIDIPropertyName, name, sizeof(name));
	/* protocol: 1 = MIDI 1.0, 2 = MIDI 2.0, -1 = not reported */
	printf("    %s name=\"%s\" protocol=%d\n", kind, name,
		(int)prop_int(e, kMIDIPropertyProtocolID));
}

static int is_online(MIDIDeviceRef d)
{
	return is_teensy(d) && prop_int(d, kMIDIPropertyOffline) == 0;
}

static int cmd_midi(void)
{
	int online = 0;
	for (ItemCount i = 0; i < MIDIGetNumberOfDevices(); i++) {
		MIDIDeviceRef d = MIDIGetDevice(i);
		if (!is_teensy(d)) continue;
		char name[256];
		prop_string(d, kMIDIPropertyName, name, sizeof(name));
		/* USBLocationID is set by the class driver; not documented. */
		printf("device offline=%d protocol=%d location=0x%08x entities=%lu name=\"%s\"\n",
			(int)prop_int(d, kMIDIPropertyOffline),
			(int)prop_int(d, kMIDIPropertyProtocolID),
			(unsigned)prop_int(d, CFSTR("USBLocationID")),
			(unsigned long)MIDIDeviceGetNumberOfEntities(d), name);
		for (ItemCount j = 0; j < MIDIDeviceGetNumberOfEntities(d); j++) {
			MIDIEntityRef en = MIDIDeviceGetEntity(d, j);
			prop_string(en, kMIDIPropertyName, name, sizeof(name));
			printf("  entity %lu name=\"%s\"\n", (unsigned long)j, name);
			for (ItemCount k = 0; k < MIDIEntityGetNumberOfSources(en); k++)
				print_endpoint("source", MIDIEntityGetSource(en, k));
			for (ItemCount k = 0; k < MIDIEntityGetNumberOfDestinations(en); k++)
				print_endpoint("destination", MIDIEntityGetDestination(en, k));
		}
		online += is_online(d);
	}
	if (!online) printf("no online CoreMIDI device named Teensy\n");
	return online == 1 ? 0 : online ? 3 : 1;
}

static int transmit(MIDIPortRef out, MIDIEndpointRef to, const UInt32 *words,
	UInt32 count)
{
	MIDIEventList list;
	MIDIEventPacket *pkt = MIDIEventListInit(&list, kMIDIProtocol_2_0);
	pkt = MIDIEventListAdd(&list, sizeof(list), pkt, 0, count, words);
	OSStatus s = pkt ? MIDISendEventList(out, to, &list) : -1;
	printf("tx");
	for (UInt32 i = 0; i < count; i++) printf(" %08x", (unsigned)words[i]);
	printf(" status=%d\n", (int)s);
	usleep(2000);
	return s == noErr;
}

static int sysex_command(MIDIPortRef out, MIDIEndpointRef to, uint32_t ab)
{
	UInt32 cmd[2] = {0x30047D7Fu, ab << 16};
	return transmit(out, to, cmd, 2);
}

static int act(MIDIPortRef out, MIDIEndpointRef to, const char *action,
	uint32_t groups)
{
	int ok = 1;
	if (!strcmp(action, "send")) {
		/* note on/off 36 on the declared groups, velocity 0xC123 */
		for (uint32_t g = 0; g < groups; g++) {
			UInt32 on[2] = {0x40902400u | (g << 24), 0xC1230000u};
			UInt32 off[2] = {0x40802400u | (g << 24), 0};
			ok &= transmit(out, to, on, 2);
			ok &= transmit(out, to, off, 2);
		}
	} else if (!strcmp(action, "seq5") || !strcmp(action, "seqd")) {
		/* A 128-bit packet, then known messages. Words 2 and 3 are text
		 * that a 2-word reader takes for the start of new messages. */
		UInt32 big[4] = {0xD0100100u, 0x54455854u, 0x64657620u, 0x41424344u};
		UInt32 note[2] = {0x40904000u, 0xC1230000u};
		UInt32 clock = 0x10F80000u;
		UInt32 last[2] = {0x40904100u, 0xC1230000u};
		UInt32 off[2] = {0x40804000u, 0};
		UInt32 off2[2] = {0x40804100u, 0};
		if (action[3] == '5') big[0] = 0x500E0054u; /* control: SysEx8 */
		ok &= sysex_command(out, to, 0x4C47); /* open the sketch's log */
		ok &= transmit(out, to, big, 4);
		ok &= transmit(out, to, note, 2);
		for (int i = 0; i < 3; i++) ok &= transmit(out, to, &clock, 1);
		ok &= transmit(out, to, last, 2);
		ok &= transmit(out, to, off, 2);
		ok &= transmit(out, to, off2, 2);
	} else if (!strcmp(action, "rc") || !strcmp(action, "rz")) {
		/* SysEx 7D 7F 52 43 or 7D 7F 52 5A */
		ok &= sysex_command(out, to, action[1] == 'c' ? 0x5243 : 0x525A);
	}
	return ok;
}

static int cmd_listen(double seconds, const char *action, uint32_t groups)
{
	MIDIDeviceRef dev = 0;
	int online = 0;
	for (ItemCount i = 0; i < MIDIGetNumberOfDevices(); i++) {
		MIDIDeviceRef d = MIDIGetDevice(i);
		if (is_online(d)) {
			dev = d;
			online++;
		}
	}
	if (online != 1) {
		printf("error %d online Teensy MIDI devices, need exactly one\n", online);
		return online ? 3 : 1;
	}
	MIDIClientRef client = 0;
	MIDIPortRef in = 0, out = 0;
	if (MIDIClientCreate(CFSTR("teensy_probe"), NULL, NULL, &client) != noErr)
		return 2;
	OSStatus st = MIDIInputPortCreateWithProtocol(client, CFSTR("in"),
		kMIDIProtocol_2_0, &in, ^(const MIDIEventList *list, void *ref) {
			const MIDIEventPacket *pkt = &list->packet[0];
			flockfile(stdout);
			for (UInt32 i = 0; i < list->numPackets; i++) {
				printf("rx@%lu", (unsigned long)(uintptr_t)ref);
				for (UInt32 w = 0; w < pkt->wordCount; w++)
					printf(" %08x", (unsigned)pkt->words[w]);
				printf("\n");
				pkt = MIDIEventPacketNext(pkt);
			}
			fflush(stdout);
			funlockfile(stdout);
		});
	if (st != noErr || MIDIOutputPortCreate(client, CFSTR("out"), &out) != noErr)
		return 2;
	int sources = 0, destinations = 0, ok = 1;
	for (ItemCount j = 0; j < MIDIDeviceGetNumberOfEntities(dev); j++) {
		MIDIEntityRef en = MIDIDeviceGetEntity(dev, j);
		for (ItemCount k = 0; k < MIDIEntityGetNumberOfSources(en); k++)
			if (MIDIPortConnectSource(in, MIDIEntityGetSource(en, k),
					(void *)(uintptr_t)(sources + 1)) == noErr)
				sources++;
	}
	if (action) {
		/* "send" goes to every destination of the device, in case macOS
		 * exposes one per block; the rest to the first one only. */
		int every = !strcmp(action, "send");
		for (ItemCount j = 0; j < MIDIDeviceGetNumberOfEntities(dev); j++) {
			MIDIEntityRef en = MIDIDeviceGetEntity(dev, j);
			for (ItemCount k = 0; k < MIDIEntityGetNumberOfDestinations(en); k++) {
				if (destinations && !every) break;
				destinations++;
				ok &= act(out, MIDIEntityGetDestination(en, k), action, groups);
			}
		}
	}
	printf("listening sources=%d seconds=%.0f\n", sources, seconds);
	fflush(stdout);
	CFRunLoopRunInMode(kCFRunLoopDefaultMode, seconds, false);
	MIDIClientDispose(client);
	if (!sources || (action && !destinations)) return 1;
	return ok ? 0 : 2;
}

int main(int argc, char **argv)
{
	if (argc == 2 && !strcmp(argv[1], "desc")) return cmd_desc();
	if (argc == 2 && !strcmp(argv[1], "midi")) return cmd_midi();
	if (argc >= 3 && argc <= 5 && !strcmp(argv[1], "listen")) {
		double s = atof(argv[2]);
		const char *a = argc >= 4 ? argv[3] : NULL;
		int send = a && !strcmp(a, "send");
		int groups = send && argc == 5 ? atoi(argv[4]) : 0;
		int valid = argc == 3 || (send ? groups >= 1 && groups <= 16
			: argc == 4 && (!strcmp(a, "seq5") || !strcmp(a, "seqd")
				|| !strcmp(a, "rc") || !strcmp(a, "rz")));
		if (s > 0 && s <= 600 && valid)
			return cmd_listen(s, a, (uint32_t)groups);
	}
	fprintf(stderr, "usage: teensy_probe desc | midi | listen SECONDS [send GROUPS|seq5|seqd|rc|rz]\n");
	return 64;
}
