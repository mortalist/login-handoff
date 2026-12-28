/* devtools-port-sync: copy Chrome's DevToolsActivePort into a CDP ws URL file.
 *
 * Only job: read ~/Library/Application Support/Google/Chrome/DevToolsActivePort
 * (port + /devtools/browser/<uuid>) and write ws://127.0.0.1:<port><path> to
 * ~/.login-handoff/cdp_ws (mode 600). If Chrome's file is gone, remove cdp_ws.
 * This binary alone gets Full Disk Access, so the python daemon doesn't need it.
 * Build: see install.sh.  Run by launchd (WatchPaths + RunAtLoad, or `launchctl kickstart`).
 */
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

static int fmt_path(char *buf, size_t size, const char *home, const char *suffix) {
    int n = snprintf(buf, size, "%s%s", home, suffix);
    return n >= 0 && (size_t)n < size;
}

int main(void) {
    const char *home = getenv("HOME");
    if (!home) return 2;
    char src[1024], dir[1024], dst[1024], tmp[1100];
    if (!fmt_path(src, sizeof src, home, "/Library/Application Support/Google/Chrome/DevToolsActivePort") ||
        !fmt_path(dir, sizeof dir, home, "/.login-handoff") ||
        !fmt_path(dst, sizeof dst, home, "/.login-handoff/cdp_ws") ||
        !fmt_path(tmp, sizeof tmp, home, "/.login-handoff/cdp_ws.tmp")) {
        return 2;
    }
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
    int fd = open(tmp, O_WRONLY | O_CREAT | O_TRUNC | O_NOFOLLOW, 0600);
    if (fd < 0) return 2;
    FILE *o = fdopen(fd, "w");
    if (!o) { close(fd); return 2; }
    fprintf(o, "ws://127.0.0.1:%s%s\n", port, path);
    fclose(o);
    return rename(tmp, dst) == 0 ? 0 : 2;
}
