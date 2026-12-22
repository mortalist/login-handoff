/* devtools-port-sync: copy Chrome's DevToolsActivePort into a CDP ws URL file.
 *
 * Only job: read ~/Library/Application Support/Google/Chrome/DevToolsActivePort
 * (port + /devtools/browser/<uuid>) and write ws://127.0.0.1:<port><path> to
 * ~/.login-handoff/cdp_ws (mode 600). If Chrome's file is gone, remove cdp_ws.
 * This binary alone gets Full Disk Access, so the python daemon doesn't need it.
 * Build: see install.sh.  Run by launchd (WatchPaths + RunAtLoad, or `launchctl kickstart`).
 */
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

int main(void) {
    const char *home = getenv("HOME");
    if (!home) return 2;
    char src[1024], dir[1024], dst[1024], tmp[1100];
    snprintf(src, sizeof src, "%s/Library/Application Support/Google/Chrome/DevToolsActivePort", home);
    snprintf(dir, sizeof dir, "%s/.login-handoff", home);
    snprintf(dst, sizeof dst, "%s/cdp_ws", dir);
    snprintf(tmp, sizeof tmp, "%s.tmp", dst);
    mkdir(dir, 0700);

    FILE *f = fopen(src, "r");
    if (!f) {
        if (errno == ENOENT) {  /* Chrome closed or remote debugging off: drop stale URL */
            unlink(dst);
            return 1;
        }
        return 3;               /* EPERM/EACCES: no Full Disk Access yet; keep existing file */
    }
    char port[32] = {0}, path[512] = {0};
    int ok = fgets(port, sizeof port, f) && fgets(path, sizeof path, f);
    fclose(f);
    if (!ok) { unlink(dst); return 1; }
    port[strcspn(port, "\r\n")] = 0;
    path[strcspn(path, "\r\n")] = 0;
    if (!port[0] || strspn(port, "0123456789") != strlen(port) || strncmp(path, "/devtools/browser/", 18) != 0) {
        unlink(dst);
        return 1;
    }
    umask(077);
    FILE *o = fopen(tmp, "w");
    if (!o) return 2;
    fprintf(o, "ws://127.0.0.1:%s%s\n", port, path);
    fclose(o);
    return rename(tmp, dst) == 0 ? 0 : 2;
}
