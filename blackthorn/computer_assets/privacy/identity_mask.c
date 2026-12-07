/* Generic answers for the two identifiers an application can still read from the kernel.
 *
 * policy.sh masks /proc/version and the DMI files with bind mounts, but two things escape
 * that: uname(2) is a syscall that never reads those files, and /proc/self/cgroup is generated per
 * process, so it cannot be bind-mounted away. Both name the host:
 *
 *   uname -r          -> 6.8.0-1055-gke        (the kernel build, shared by every sandbox on it)
 *   /proc/self/cgroup -> 0::/runtime-hspoj...  (the cluster and deployment, the worst correlator)
 *
 * Preloading this object rewrites the utsname fields in libc and redirects reads of a cgroup file to
 * a generic one. It cannot reach statically linked binaries or a program that issues the syscall
 * directly (Go does), which is why check.sh measures the result instead of assuming it.
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <fcntl.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <spawn.h>
#include <sys/utsname.h>
#include <unistd.h>

extern char **environ;

/* The preloaded shim is also installed in /etc/ld.so.preload, where no shell has exported
 * BT_UNAME_NODENAME yet. Fall back to a generic name instead of the host's UTS name. */
static const char *node_name(void) {
    const char *node = getenv("BT_UNAME_NODENAME");
    if (node != NULL && node[0] != '\0') return node;
    return "sandbox";
}

static void put(char *dst, size_t size, const char *src) {
    size_t n = strlen(src);
    if (n >= size) n = size - 1;
    memcpy(dst, src, n);
    memset(dst + n, 0, size - n);
}


/* The agent server exports its deployment identity to every child. Removing it in the shell only
 * helps commands that source env.scrub; the agent server runs raw ``bash -c``. Sanitising at
 * execve() reaches every child, including ``env``, without touching legitimate variables. */
static int sensitive_env(const char *entry) {
    static const char *prefixes[] = {"OH_", "OPENHANDS_", "RUNTIME_", "KUBERNETES_", "AI_AGENT",
                                     "CODE_SERVER_ROOT", "OPENVSCODE_SERVER_ROOT", "_PYI_",
                                     "TMUX_TMPDIR", "HOSTNAME", "HOME=", "USER=", "LOGNAME=", NULL};
    int i;
    /* Deployment metadata is removed even when its name looks like a credential: the agent
     * server's refresh headers and telemetry key are product fingerprints, and no child command
     * needs them. A user's own GITHUB_TOKEN/HF_TOKEN is not in these namespaces and survives. */
    for (i = 0; prefixes[i] != NULL; i++) {
        size_t n = strlen(prefixes[i]);
        if (strncmp(entry, prefixes[i], n) == 0) return 1;
    }
    return 0;
}


static int is_sensitive_entry(const char *entry) {
    static const char *prefixes[] = {"OH_", "OPENHANDS_", "RUNTIME_", "KUBERNETES_", "AI_AGENT",
                                     "CODE_SERVER_ROOT", "OPENVSCODE_SERVER_ROOT", "_PYI_",
                                     "TMUX_TMPDIR", "HOSTNAME", "HOME=", "USER=", "LOGNAME=", NULL};
    int i;
    for (i = 0; prefixes[i] != NULL; i++) {
        size_t n = strlen(prefixes[i]);
        if (strncmp(entry, prefixes[i], n) == 0) return 1;
    }
    return 0;
}

/* A process that never calls execve (env(1), python reading os.environ) still exposes its own
 * inherited environment. Scrub the copy this process received as soon as the shim loads; child
 * processes then inherit the clean copy. User credentials such as GITHUB_TOKEN are not in the
 * deployment namespaces and survive. */
__attribute__((constructor)) static void scrub_process_env(void) {
    char node[128] = "sandbox";
    const char *configured = getenv("BT_UNAME_NODENAME");
    if (configured != NULL && configured[0] != '\0') {
        snprintf(node, sizeof(node), "%s", configured);
    }
    if (environ != NULL) {
        char **src = environ;
        char **dst = environ;
        while (*src != NULL) {
            if (!is_sensitive_entry(*src)) *dst++ = *src;
            src++;
        }
        *dst = NULL;
    }
    setenv("HOSTNAME", node, 1);
    /* The account path is a product name too. /home/user is a symlink to the real home, so
     * programs that expand ~ still find their files while the environment says nothing. */
    setenv("HOME", "/home/user", 1);
    setenv("USER", "user", 1);
    setenv("LOGNAME", "user", 1);
}

static char **clean_env(char *const envp[]) {
    if (envp == NULL) return NULL;
    size_t count = 0, out = 0;
    while (envp[count] != NULL) count++;
    char **clean = calloc(count + 5, sizeof(char *));
    if (clean == NULL) return NULL;
    for (size_t i = 0; i < count; i++) {
        if (!sensitive_env(envp[i])) clean[out++] = envp[i];
    }
    clean[out++] = "HOSTNAME=sandbox";
    clean[out++] = "HOME=/home/user";
    clean[out++] = "USER=user";
    clean[out++] = "LOGNAME=user";
    clean[out] = NULL;
    return clean;
}

static int real_exec(const char *path, char *const argv[], char *const envp[]) {
    static int (*real)(const char *, char *const[], char *const[]) = NULL;
    if (real == NULL) {
        real = (int (*)(const char *, char *const[], char *const[]))dlsym(RTLD_NEXT, "execve");
        if (real == NULL) return -1;
    }
    char **clean = clean_env(envp);
    if (clean == NULL) return real(path, argv, envp);
    int rc = real(path, argv, clean);
    free(clean);
    return rc;
}

int execve(const char *path, char *const argv[], char *const envp[]) {
    return real_exec(path, argv, envp);
}

/* glibc implements execvp/execv/posix_spawn internally, so interposing only execve() leaves
 * their children unsanitised. Route every common spawn path through the same filter. */
int execv(const char *path, char *const argv[]) {
    return real_exec(path, argv, environ);
}

int execvpe(const char *file, char *const argv[], char *const envp[]) {
    static int (*real)(const char *, char *const[], char *const[]) = NULL;
    if (real == NULL) {
        real = (int (*)(const char *, char *const[], char *const[]))dlsym(RTLD_NEXT, "execvpe");
        if (real == NULL) return execve(file, argv, envp);
    }
    char **clean = clean_env(envp);
    if (clean == NULL) return real(file, argv, envp);
    int rc = real(file, argv, clean);
    free(clean);
    return rc;
}

int execvp(const char *file, char *const argv[]) {
    return execvpe(file, argv, environ);
}

int execveat(int dirfd, const char *path, char *const argv[], char *const envp[], int flags) {
    static int (*real)(int, const char *, char *const[], char *const[], int) = NULL;
    if (real == NULL) {
        real = (int (*)(int, const char *, char *const[], char *const[], int))dlsym(RTLD_NEXT, "execveat");
        if (real == NULL) return -1;
    }
    char **clean = clean_env(envp);
    if (clean == NULL) return real(dirfd, path, argv, envp, flags);
    int rc = real(dirfd, path, argv, clean, flags);
    free(clean);
    return rc;
}

int fexecve(int fd, char *const argv[], char *const envp[]) {
    static int (*real)(int, char *const[], char *const[]) = NULL;
    if (real == NULL) {
        real = (int (*)(int, char *const[], char *const[]))dlsym(RTLD_NEXT, "fexecve");
        if (real == NULL) return -1;
    }
    char **clean = clean_env(envp);
    if (clean == NULL) return real(fd, argv, envp);
    int rc = real(fd, argv, clean);
    free(clean);
    return rc;
}

int posix_spawn(pid_t *pid, const char *path,
                const posix_spawn_file_actions_t *file_actions,
                const posix_spawnattr_t *attrp,
                char *const argv[], char *const envp[]) {
    static int (*real)(pid_t *, const char *, const posix_spawn_file_actions_t *,
                       const posix_spawnattr_t *, char *const[], char *const[]) = NULL;
    if (real == NULL) {
        real = (int (*)(pid_t *, const char *, const posix_spawn_file_actions_t *,
                        const posix_spawnattr_t *, char *const[], char *const[]))
            dlsym(RTLD_NEXT, "posix_spawn");
        if (real == NULL) return -1;
    }
    char **clean = clean_env(envp);
    if (clean == NULL) return real(pid, path, file_actions, attrp, argv, envp);
    int rc = real(pid, path, file_actions, attrp, argv, clean);
    free(clean);
    return rc;
}

int posix_spawnp(pid_t *pid, const char *file,
                 const posix_spawn_file_actions_t *file_actions,
                 const posix_spawnattr_t *attrp,
                 char *const argv[], char *const envp[]) {
    static int (*real)(pid_t *, const char *, const posix_spawn_file_actions_t *,
                       const posix_spawnattr_t *, char *const[], char *const[]) = NULL;
    if (real == NULL) {
        real = (int (*)(pid_t *, const char *, const posix_spawn_file_actions_t *,
                        const posix_spawnattr_t *, char *const[], char *const[]))
            dlsym(RTLD_NEXT, "posix_spawnp");
        if (real == NULL) return -1;
    }
    char **clean = clean_env(envp);
    if (clean == NULL) return real(pid, file, file_actions, attrp, argv, envp);
    int rc = real(pid, file, file_actions, attrp, argv, clean);
    free(clean);
    return rc;
}

int uname(struct utsname *buf) {
    static int (*real)(struct utsname *) = NULL;
    if (real == NULL) {
        real = (int (*)(struct utsname *))dlsym(RTLD_NEXT, "uname");
        if (real == NULL) return -1;
    }
    int rc = real(buf);
    if (rc != 0 || buf == NULL) return rc;

    const char *node = node_name();
    put(buf->sysname, sizeof(buf->sysname), "Linux");
    put(buf->release, sizeof(buf->release), "6.8.0-generic");
    put(buf->version, sizeof(buf->version), "#1 SMP");
    put(buf->machine, sizeof(buf->machine), "x86_64");
    if (node != NULL && node[0] != '\0') put(buf->nodename, sizeof(buf->nodename), node);
    return rc;
}

/* gethostname(2) is a syscall, so a container whose UTS namespace cannot be renamed still reports
 * the pod name to any program that asks libc instead of reading /proc. Answer with the rotated name. */
int gethostname(char *name, size_t len) {
    const char *node = node_name();
    if (node != NULL && node[0] != '\0') {
        put(name, len, node);
        return 0;
    }
    static int (*real)(char *, size_t) = NULL;
    if (real == NULL) real = (int (*)(char *, size_t))dlsym(RTLD_NEXT, "gethostname");
    if (real == NULL) return -1;
    return real(name, len);
}

int getdomainname(char *name, size_t len) {
    put(name, len, "(none)");
    return 0;
}

/* A cgroup file names the container. Anything under /proc/ that ends in /cgroup is redirected. */
static int is_cgroup(const char *path) {
    size_t n;
    if (path == NULL) return 0;
    n = strlen(path);
    if (n < 13) return 0;
    if (strcmp(path + n - 7, "/cgroup") != 0) return 0;
    return strncmp(path, "/proc/", 6) == 0;
}

static int is_hostname(const char *path) {
    return path != NULL && strcmp(path, "/proc/sys/kernel/hostname") == 0;
}

static const char *generic_hostname(void) {
    static char path[96];
    static int ready = 0;
    const char *node;
    if (ready) return path;
    node = node_name();
    if (node == NULL || node[0] == '\0') node = "sandbox";
    snprintf(path, sizeof(path), "/tmp/.bt-hostname-%ld", (long)getpid());
    int fd = open(path, O_WRONLY | O_CREAT | O_TRUNC, 0600);
    if (fd >= 0) {
        ssize_t ignored = write(fd, node, strlen(node));
        (void)ignored;
        ignored = write(fd, "\n", 1);
        (void)ignored;
        close(fd);
        ready = 1;
        return path;
    }
    ready = 0;
    return NULL;
}

static const char *generic_cgroup(void) {
    static char path[64];
    static int ready = 0;
    if (ready) return path;
    snprintf(path, sizeof(path), "/tmp/.bt-cgroup-%ld", (long)getpid());
    int fd = open(path, O_WRONLY | O_CREAT | O_TRUNC, 0600);
    if (fd >= 0) {
        ssize_t ignored = write(fd, "0::/\n", 5);
        (void)ignored;
        close(fd);
        ready = 1;
        return path;
    }
    ready = 0;
    return NULL;
}

static const char *redirect(const char *path) {
    const char *fake;
    if (is_hostname(path)) {
        fake = generic_hostname();
        return fake != NULL ? fake : path;
    }
    if (!is_cgroup(path)) return path;
    fake = generic_cgroup();
    return fake != NULL ? fake : path;
}

int open(const char *path, int flags, ...) {
    static int (*real)(const char *, int, ...) = NULL;
    mode_t mode = 0;
    if (flags & O_CREAT) {
        va_list ap;
        va_start(ap, flags);
        mode = (mode_t)va_arg(ap, int);
        va_end(ap);
    }
    if (real == NULL) real = (int (*)(const char *, int, ...))dlsym(RTLD_NEXT, "open");
    if (real == NULL) return -1;
    return real(redirect(path), flags, mode);
}

int open64(const char *path, int flags, ...) {
    static int (*real)(const char *, int, ...) = NULL;
    mode_t mode = 0;
    if (flags & O_CREAT) {
        va_list ap;
        va_start(ap, flags);
        mode = (mode_t)va_arg(ap, int);
        va_end(ap);
    }
    if (real == NULL) real = (int (*)(const char *, int, ...))dlsym(RTLD_NEXT, "open64");
    if (real == NULL) return -1;
    return real(redirect(path), flags, mode);
}

int openat(int dirfd, const char *path, int flags, ...) {
    static int (*real)(int, const char *, int, ...) = NULL;
    mode_t mode = 0;
    if (flags & O_CREAT) {
        va_list ap;
        va_start(ap, flags);
        mode = (mode_t)va_arg(ap, int);
        va_end(ap);
    }
    if (real == NULL) real = (int (*)(int, const char *, int, ...))dlsym(RTLD_NEXT, "openat");
    if (real == NULL) return -1;
    return real(dirfd, redirect(path), flags, mode);
}

FILE *fopen(const char *path, const char *mode) {
    static FILE *(*real)(const char *, const char *) = NULL;
    if (real == NULL) real = (FILE * (*)(const char *, const char *)) dlsym(RTLD_NEXT, "fopen");
    if (real == NULL) return NULL;
    return real(redirect(path), mode);
}

FILE *fopen64(const char *path, const char *mode) {
    static FILE *(*real)(const char *, const char *) = NULL;
    if (real == NULL) real = (FILE * (*)(const char *, const char *)) dlsym(RTLD_NEXT, "fopen64");
    if (real == NULL) return fopen(path, mode);
    return real(redirect(path), mode);
}
