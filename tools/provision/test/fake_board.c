#define _DEFAULT_SOURCE
/* Host stand-in for a board's console, using the real sn_prov_parse.c, so the
 * totem script can be tested end to end without hardware.
 *   fake_board <anchor|wearable|esp32> <statefile> <fd>
 * Reads lines from fd, answers like the firmware, prints log noise, and
 * "reboots" (reloads state from the file) after SET/ERASE. */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#include "sn_prov_proto.h"

static int role, site, dev_id, fd, has_key, esp_image;
static const char *state;

static void out(const char *s) { (void)!write(fd, s, strlen(s)); }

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
					 sn_prov_role_name(base_role), site ? site : 0xFFFF,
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
			remove(state);
			out("SN-OK erased, rebooting\r\n");
			load();
			break;
		}
	}
	return 0;
}
