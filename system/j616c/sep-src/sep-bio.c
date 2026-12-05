// SPDX-License-Identifier: GPL-2.0-only OR MIT
/*
 * sep-bio: drive /dev/sep-bio (apple_sep, biometric UAPI v4) from the loop
 * initramfs, where there is no fprintd. One JSON object per line on stdout;
 * guidance for the person at the Mac goes to the kernel console as
 * "LOOP: TOUCH ID: ..." (on the panel, and it keeps WD1's idle bound fed).
 *
 *   sep-bio info                    GET_INFO + LIST (opening the device
 *                                   activates the fingerprint path)
 *   sep-bio enrol <label> <seconds> one finger, all stages, then the uuid
 *   sep-bio verify <seconds>        one match attempt: match / no-match
 *
 * Never deletes anything.
 */
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/random.h>
#include <time.h>
#include <unistd.h>
#include "apple-sep.h"

static double now(void)
{
	struct timespec t;
	clock_gettime(CLOCK_MONOTONIC, &t);
	return t.tv_sec + t.tv_nsec / 1e9;
}

static void say(const char *msg)
{
	int k = open("/dev/kmsg", O_WRONLY);
	if (k >= 0) {
		dprintf(k, "<6>LOOP: TOUCH ID: %s\n", msg);
		close(k);
	}
}

static void hex(const unsigned char *b, int n, char *out)
{
	for (int i = 0; i < n; i++)
		sprintf(out + 2 * i, "%02x", b[i]);
}

static const char *guidance(unsigned g)
{
	switch (g) {
	case SEP_BIO_GUIDANCE_PLACE: return "place your finger on the Touch ID key";
	case SEP_BIO_GUIDANCE_LIFT_AND_MOVE: return "lift and place it again, a little moved";
	case SEP_BIO_GUIDANCE_HOLD_STILL: return "hold still";
	default: return NULL;
	}
}

static int open_dev(void)
{
	int fd = open("/dev/sep-bio", O_RDWR | O_CLOEXEC);
	if (fd < 0)
		printf("{\"op\":\"open\",\"ok\":false,\"errno\":%d,\"error\":\"%s\"}\n", errno, strerror(errno));
	return fd;
}

static int info(int fd)
{
	struct sep_bio_info in = { 0 };
	struct sep_bio_list li = { 0 };
	int r1 = ioctl(fd, SEP_BIO_GET_INFO, &in), e1 = errno;
	int r2 = ioctl(fd, SEP_BIO_LIST, &li), e2 = errno;
	printf("{\"op\":\"info\",\"ok\":%s,\"errno\":%d,\"version\":%u,\"sensor_present\":%u,"
	       "\"enrolled\":%u,\"capacity\":%u,\"enroll_stages\":%u,\"list_errno\":%d,\"listed\":%u}\n",
	       r1 == 0 ? "true" : "false", r1 ? e1 : 0, in.version, in.sensor_present,
	       in.enrolled, in.capacity, in.enroll_stages, r2 ? e2 : 0, r2 ? 0 : li.count);
	return r1 == 0 ? 0 : 1;
}

static int enrol(int fd, const char *label, double secs)
{
	struct sep_bio_enrol_start st = { 0 };
	strncpy((char *)st.label, label, SEP_BIO_LABEL_LEN - 1);
	if (ioctl(fd, SEP_BIO_ENROL_START, &st)) {
		printf("{\"op\":\"enrol\",\"ok\":false,\"stage\":\"start\",\"errno\":%d,\"error\":\"%s\"}\n", errno, strerror(errno));
		return 1;
	}
	say("enrolment started: place your finger on the Touch ID key, lift, repeat");
	double end = now() + secs;
	unsigned last_g = 99, last_stage = 0, samples = 0;
	while (now() < end) {
		struct pollfd p = { .fd = fd, .events = POLLIN };
		poll(&p, 1, 500);
		struct sep_bio_enrol_poll r = { 0 };
		if (ioctl(fd, SEP_BIO_ENROL_POLL, &r)) {
			printf("{\"op\":\"enrol\",\"ok\":false,\"stage\":\"poll\",\"errno\":%d}\n", errno);
			return 1;
		}
		if (r.guidance != last_g && guidance(r.guidance))
			say(guidance(r.guidance));
		last_g = r.guidance;
		if (r.state == SEP_BIO_STATE_PROGRESS && r.stage > last_stage) {
			char m[96];
			last_stage = r.stage;
			samples++;
			snprintf(m, sizeof(m), "sample %u of %u accepted (%u%%)", r.stage, r.stages_total, r.progress_percent);
			say(m);
			printf("{\"op\":\"enrol-progress\",\"stage\":%u,\"stages_total\":%u,\"percent\":%u,\"t\":%.1f}\n",
			       r.stage, r.stages_total, r.progress_percent, secs - (end - now()));
			fflush(stdout);
		}
		if (r.state == SEP_BIO_STATE_DONE || r.state == SEP_BIO_STATE_FAILED) {
			char u[2 * SEP_BIO_UUID_LEN + 1];
			hex(r.uuid, SEP_BIO_UUID_LEN, u);
			say(r.state == SEP_BIO_STATE_DONE ? "enrolment complete" : "enrolment failed");
			printf("{\"op\":\"enrol\",\"ok\":%s,\"state\":%u,\"status\":%u,\"samples\":%u,\"uuid\":\"%s\"}\n",
			       r.state == SEP_BIO_STATE_DONE ? "true" : "false", r.state, r.status, samples, u);
			return r.state == SEP_BIO_STATE_DONE ? 0 : 1;
		}
	}
	ioctl(fd, SEP_BIO_CANCEL);
	say("enrolment timed out");
	printf("{\"op\":\"enrol\",\"ok\":false,\"stage\":\"timeout\",\"samples\":%u}\n", samples);
	return 1;
}

static int verify(int fd, double secs)
{
	struct sep_bio_verify_start st = { 0 };
	if (getrandom(st.nonce, sizeof(st.nonce), 0) != (ssize_t)sizeof(st.nonce)) {
		printf("{\"op\":\"verify\",\"ok\":false,\"stage\":\"nonce\"}\n");
		return 1;
	}
	if (ioctl(fd, SEP_BIO_VERIFY_START, &st)) {
		printf("{\"op\":\"verify\",\"ok\":false,\"stage\":\"start\",\"errno\":%d,\"error\":\"%s\"}\n", errno, strerror(errno));
		return 1;
	}
	say("verify: touch the Touch ID key with the enrolled finger");
	double end = now() + secs;
	unsigned last_g = 99;
	while (now() < end) {
		struct pollfd p = { .fd = fd, .events = POLLIN };
		poll(&p, 1, 500);
		struct sep_bio_verify_poll r = { 0 };
		if (ioctl(fd, SEP_BIO_VERIFY_POLL, &r)) {
			printf("{\"op\":\"verify\",\"ok\":false,\"stage\":\"poll\",\"errno\":%d}\n", errno);
			return 1;
		}
		if (r.guidance != last_g && guidance(r.guidance))
			say(guidance(r.guidance));
		last_g = r.guidance;
		if (r.state == SEP_BIO_STATE_DONE || r.state == SEP_BIO_STATE_FAILED) {
			char u[2 * SEP_BIO_UUID_LEN + 1];
			hex(r.uuid, SEP_BIO_UUID_LEN, u);
			const char *res = r.result == SEP_BIO_MATCH ? "match" : r.result == SEP_BIO_NO_MATCH ? "no-match" : "not-compared";
			say(r.result == SEP_BIO_MATCH ? "match" : "no match");
			printf("{\"op\":\"verify\",\"ok\":%s,\"state\":%u,\"status\":%u,\"result\":\"%s\",\"uuid\":\"%s\"}\n",
			       r.state == SEP_BIO_STATE_DONE ? "true" : "false", r.state, r.status, res, u);
			return r.result == SEP_BIO_MATCH ? 0 : 2;
		}
	}
	ioctl(fd, SEP_BIO_CANCEL);
	say("verify timed out");
	printf("{\"op\":\"verify\",\"ok\":false,\"stage\":\"timeout\"}\n");
	return 1;
}

int main(int argc, char **argv)
{
	if (argc < 2)
		return 64;
	int fd = open_dev();
	if (fd < 0)
		return 1;
	int rc = 64;
	if (!strcmp(argv[1], "info"))
		rc = info(fd);
	else if (!strcmp(argv[1], "enrol") && argc == 4)
		rc = enrol(fd, argv[2], atof(argv[3]));
	else if (!strcmp(argv[1], "verify") && argc == 3)
		rc = verify(fd, atof(argv[2]));
	fflush(stdout);
	close(fd);
	return rc;
}
