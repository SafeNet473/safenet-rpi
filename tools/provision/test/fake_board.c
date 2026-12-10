#define _DEFAULT_SOURCE
/* Host stand-in for a board's console, using the real sn_prov_parse.c, so the
 * totem script can be tested end to end without hardware.
 *   fake_board <anchor|wearable|esp32> <statefile> <fd>
 * Reads lines from fd, answers like the firmware, prints log noise, and
 * "reboots" (reloads state from the file) after SET/ERASE.
 *
 * An anchor has an ESP32 behind it for "SN ESP ...": it takes the nRF's
 * company FAKE_ESP_ADOPT_MS (default 800) after the nRF's boot, as the real
 * one does from the status frame, and reports mesh=FAKE_ESP_MESH (default 0).
 * FAKE_ESP=old: an ESP32 from before SN ESP (never answers); FAKE_ESP=none:
 * the nRF has no ESP32; FAKE_ESP=nrfold: nRF firmware without SN ESP. */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#include "sn_prov_proto.h"

static int role, site, dev_id, fd, has_key, esp_image;
static const char *state;

static void out(const char *s) { (void)!write(fd, s, strlen(s)); }

static int esp_company;   /* what the fake ESP32 has stored, 0 = nothing */
static double booted;     /* when the nRF last "rebooted" */

static double now_s(void)
{
	struct timespec t;

	clock_gettime(CLOCK_MONOTONIC, &t);
	return t.tv_sec + t.tv_nsec / 1e9;
}

static const char *env_or(const char *k, const char *d)
{
	return getenv(k) ? getenv(k) : d;
}

/* The ESP32 adopts a provisioned nRF's company once the nRF has been up a
 * moment (its first status frame, then the ESP32's reboot). */
static void esp_tick(void)
{
	if (site && esp_company != site &&
	    (now_s() - booted) * 1000 >= atoi(env_or("FAKE_ESP_ADOPT_MS", "800"))) {
		esp_company = site;
	}
}

static void esp_line(const struct sn_prov_cmd *c)
{
	const char *mode = env_or("FAKE_ESP", "new");
	struct sn_prov_cmd e;
	char b[260];

	if (!strcmp(mode, "nrfold")) {
		out("SN-ERR unknown command\r\n");
		return;
	}
	if (!strcmp(mode, "none")) {
		out("SN-ERR no ESP32 on this board\r\n");
		return;
	}
	if (!strcmp(mode, "old")) {
		usleep(SN_PROV_ESP_TIMEOUT_MS * 1000);
		out("SN-ERR esp32 did not answer (firmware from before SN ESP, or the link is down)\r\n");
		return;
	}
	esp_tick();
	sn_prov_parse(c->fwd, &e);
	if (e.kind == SN_CMD_QUERY) {
		snprintf(b, sizeof(b),
			 "SN-PROV v=2 kind=esp32 role=anchor company=0x%04x id=0 key=0 prov=%d fw=%s "
			 "board=esp32 uid=7c87ce4c9784 mesh=%s\r\n",
			 esp_company, esp_company != 0, SN_FW_VERSION,
			 esp_company ? env_or("FAKE_ESP_MESH", "0") : "0");
		out(b);
	} else if (e.kind == SN_CMD_ERASE) {
		esp_company = 0;
		booted = now_s(); /* it takes the nRF's company again */
		out("SN-OK erased, rebooting\r\n");
	} else if (e.kind == SN_CMD_SET) {
		const char *why = sn_prov_check_set(&e, SN_ROLE_ROOT);

		if (!why && e.role != SN_ROLE_ANCHOR) {
			why = "this ESP32 runs the anchor image, flash the root image";
		}
		if (why) {
			snprintf(b, sizeof(b), "SN-ERR %s\r\n", why);
			out(b);
		} else {
			esp_company = (int)e.company;
			out("SN-OK set, rebooting\r\n");
		}
	}
}

static void load(void)
{
	FILE *f = fopen(state, "r");

	site = 0;
	dev_id = 0;
	has_key = 0;
	if (f) {
		if (fscanf(f, "%d %d %d %d", &site, &dev_id, &role, &has_key) != 4) {
			site = 0;
		}
		fclose(f);
	}
	/* boot log, like the real firmware (contains SN-PROV but not "SN-PROV v=") */
	char b[160];
	snprintf(b, sizeof(b), "[00:00:00.010] <wrn> sn_prov: %s\r\nI (300) boot: noise\r\n",
		 site ? "provisioned" : "not provisioned");
	out(b);
	booted = now_s();
}

int main(int argc, char **argv)
{
	int base_role;
	char line[128];
	size_t n = 0;
	char ch;

	if (argc != 4) {
		return 2;
	}
	base_role = !strcmp(argv[1], "anchor") ? SN_ROLE_ANCHOR
		  : !strcmp(argv[1], "wearable") ? SN_ROLE_WEARABLE : SN_ROLE_ROOT;
	state = argv[2];
	fd = atoi(argv[3]);
	role = base_role;
	/* ESP32: root and anchor are different images. */
	esp_image = getenv("FAKE_ESP_IMAGE") && !strcmp(getenv("FAKE_ESP_IMAGE"), "root")
		    ? SN_ROLE_ROOT : SN_ROLE_ANCHOR;
	load();

	while (read(fd, &ch, 1) == 1) {
		if (ch != '\r' && ch != '\n') {
			if (n < sizeof(line) - 1) {
				line[n++] = ch;
			}
			continue;
		}
		if (!n) {
			continue;
		}
		line[n] = 0;
		n = 0;

		struct sn_prov_cmd c;
		char b[260];
		const char *why;

		out("[00:00:01.000] <inf> anchor: -> SIGHTING wearable=64 (log noise)\r\n");
		sn_prov_parse(line, &c);
		switch (c.kind) {
		case SN_CMD_NONE:
			break;
		case SN_CMD_QUERY:
			if (base_role == SN_ROLE_ROOT) {
				/* An ESP32 reports its image's role (FAKE_ESP_IMAGE). */
				snprintf(b, sizeof(b),
					 "SN-PROV v=2 kind=esp32 role=%s company=0x%04x id=0 key=0 prov=%d fw=%s board=esp32 uid=%s\r\n",
					 sn_prov_role_name(esp_image), site, site != 0, SN_FW_VERSION,
					 getenv("FAKE_UID") ? getenv("FAKE_UID") : "b03fd3519ce0");
			} else {
				snprintf(b, sizeof(b),
					 "SN-PROV v=2 kind=nrf role=%s company=0x%04x id=%d key=%d prov=%d fw=%s board=%s uid=%s\r\n",
					 sn_prov_role_name(base_role), site ? site : (int)strtol(env_or("FAKE_COMPANY", "0xffff"), NULL, 16),
					 site ? dev_id : (getenv("FAKE_ID") ? atoi(getenv("FAKE_ID")) : (base_role == SN_ROLE_ANCHOR ? 1 : 64)),
					 has_key && site, site != 0,
					 SN_FW_VERSION, getenv("FAKE_BOARD") ? getenv("FAKE_BOARD") : "promicro_nrf52840", getenv("FAKE_UID") ? getenv("FAKE_UID") : (base_role == SN_ROLE_ANCHOR ? "a1b2c3d4e5f60708" : "1122334455667788"));
			}
			out(b);
			break;
		case SN_CMD_BAD:
			snprintf(b, sizeof(b), "SN-ERR %s\r\n", c.err);
			out(b);
			break;
		case SN_CMD_BOOT:
			out("SN-ERR no UF2 in the fake\r\n");
			break;
		case SN_CMD_ESP:
			if (base_role == SN_ROLE_ANCHOR) {
				esp_line(&c);
			} else if (base_role == SN_ROLE_WEARABLE) {
				out("SN-ERR no ESP32 on this board\r\n");
			} else {
				out("SN-ERR this is the ESP32: send SN? or SN SET ... here\r\n");
			}
			break;
		case SN_CMD_SET: {
			why = sn_prov_check_set(&c, base_role);
			if (!why && base_role == SN_ROLE_ROOT && c.role != esp_image) {
				why = "this ESP32 runs the other image"; /* as sn_prov_esp.c */
			}
			if (why) {
				snprintf(b, sizeof(b), "SN-ERR %s\r\n", why);
				out(b);
				break;
			}
			FILE *f = fopen(state, "w");

			fprintf(f, "%ld %ld %d %d\n", c.company, c.id < 0 ? 0 : c.id,
				base_role == SN_ROLE_ROOT ? c.role : base_role, c.has_key || has_key);
			fclose(f);
			/* FAKE_SILENT_OK: reboot before the reply leaves, as the
			 * nRF firmware before 2026-12-02 did. */
			if (!getenv("FAKE_SILENT_OK")) {
				out("SN-OK set, rebooting\r\n");
			}
			usleep(300000);
			load();
			break;
		}
		case SN_CMD_ERASE:
			if (base_role == SN_ROLE_ANCHOR) {
				esp_company = 0; /* SN ERASE on an anchor nRF erases its ESP32 too */
			}
			remove(state);
			out("SN-OK erased, rebooting\r\n");
			load();
			break;
		}
	}
	return 0;
}
