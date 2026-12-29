/* The part of macOS' libSystem that a small command-line program needs, on Linux.
 *
 * Differences that matter here: Apple passes variable arguments on the stack, struct stat, flags and error numbers are
 * laid out differently, pages have 16 KB, and locks are initialized by the program itself with Apple's constants.
 * Pointers to functions can be signed on arm64e, so they lose their signature before they are called. */
#define _GNU_SOURCE
#include "machorun.h"
#include <ctype.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <linux/futex.h>
#include <math.h>
#include <pthread.h>
#include <sched.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <sys/mman.h>
#include <sys/random.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/time.h>
#include <sys/uio.h>
#include <time.h>
#include <unistd.h>

#define PAGE 0x4000ul
#define PLAIN(f) ((__typeof__(f))((uint64_t)(f) & 0xffffffffffffull))
static int tracing;
static const char *program_name = "program";
#define TRACE(...) do { if (tracing) { fprintf(stderr, "machorun: " __VA_ARGS__); fputc('\n', stderr); } } while (0)

/* --- printf ---------------------------------------------------------------------------------------------------- */

struct text { char *data; size_t length, room; };
static void add(struct text *t, const char *data, size_t length) {
    if (t->length + length + 1 > t->room) {
        t->room = (t->length + length + 1) * 2;
        t->data = realloc(t->data, t->room);
        if (!t->data) die("out of memory");
    }
    memcpy(t->data + t->length, data, length);
    t->length += length;
    t->data[t->length] = 0;
}

/* Apple's va_list is a pointer to 8-byte slots. */
static struct text format_text(const char *f, const uint64_t *arg) {
    struct text out = {0};
    int error = errno;
    add(&out, "", 0);
    while (*f) {
        size_t plain = strcspn(f, "%");
        add(&out, f, plain);
        f += plain;
        if (!*f) break;
        char spec[64] = "%";
        int n = 1, wide = 0;
        for (f++; *f && strchr("-+ #0123456789.*'", *f); f++) {
            if (*f == '*') n += snprintf(spec + n, sizeof spec - n, "%d", (int)*arg++);
            else spec[n++] = *f;
            if (n > 48) die("printf format is too long");
        }
        for (; *f && strchr("hljztqL", *f); f++) {
            if (*f == 'h') wide--;
            else wide = 2;
        }
        char kind = *f ? *f++ : '%', small[512], *big = small;
        uint64_t v = kind == '%' || kind == 'm' ? 0 : *arg++;
        double d;
        memcpy(&d, &v, 8);
        int length;
#define PUT(value) do { length = snprintf(small, sizeof small, spec, value); \
        if (length >= (int)sizeof small) { big = malloc(length + 1); snprintf(big, length + 1, spec, value); } } while (0)
        switch (kind) {
        case 'd': case 'i':
            strcpy(spec + n, "lld");
            PUT((long long)(wide == 2 ? (int64_t)v : wide == 0 ? (int32_t)v : wide == -1 ? (int16_t)v : (int8_t)v));
            break;
        case 'u': case 'x': case 'X': case 'o':
            spec[n] = spec[n + 1] = 'l'; spec[n + 2] = kind; spec[n + 3] = 0;
            PUT((unsigned long long)(wide == 2 ? v : wide == 0 ? (uint32_t)v : wide == -1 ? (uint16_t)v : (uint8_t)v));
            break;
        case 'c': strcpy(spec + n, "c"); PUT((int)v); break;
        case 's': strcpy(spec + n, "s"); PUT(v ? (const char *)v : "(null)"); break;
        case 'p': length = snprintf(small, sizeof small, "0x%llx", (unsigned long long)v); break;
        case 'f': case 'F': case 'e': case 'E': case 'g': case 'G': case 'a': case 'A':
            spec[n] = kind; spec[n + 1] = 0; PUT(d); break;
        case 'm': length = snprintf(small, sizeof small, "%s", strerror(error)); break;
        case '%': small[0] = '%'; length = 1; break;
        default: die("printf format %%%c isn't supported", kind);
        }
#undef PUT
        add(&out, big, length);
        if (big != small) free(big);
    }
    return out;
}

static int put_file(FILE *f, const char *format, const uint64_t *arg) {
    struct text t = format_text(format, arg);
    int n = fwrite(t.data, 1, t.length, f) == t.length ? (int)t.length : -1;
    free(t.data);
    return n;
}
static int put_buffer(char *to, size_t room, const char *format, const uint64_t *arg) {
    struct text t = format_text(format, arg);
    if (room) {
        size_t n = t.length < room ? t.length : room - 1;
        memcpy(to, t.data, n);
        to[n] = 0;
    }
    free(t.data);
    return t.length;
}
int v_printf(const char *f, const uint64_t *a) { return put_file(stdout, f, a); }
int v_fprintf(FILE *o, const char *f, const uint64_t *a) { return put_file(o, f, a); }
int v_snprintf(char *s, size_t n, const char *f, const uint64_t *a) { return put_buffer(s, n, f, a); }
int v_sprintf(char *s, const char *f, const uint64_t *a) { return put_buffer(s, SIZE_MAX, f, a); }
int v_snprintf_chk(char *s, size_t n, int x, size_t y, const char *f, const uint64_t *a) { (void)x; (void)y; return put_buffer(s, n, f, a); }
int v_sprintf_chk(char *s, int x, size_t y, const char *f, const uint64_t *a) { (void)x; return put_buffer(s, y, f, a); }
int v_asprintf(char **s, const char *f, const uint64_t *a) { struct text t = format_text(f, a); *s = t.data; return t.length; }
int v_dprintf(int fd, const char *f, const uint64_t *a) {
    struct text t = format_text(f, a);
    int n = write(fd, t.data, t.length);
    free(t.data);
    return n;
}

/* Variable arguments start at the caller's stack pointer: hand it on as one more ordinary argument. */
#define VARIADIC(name, target, reg) int name(void); \
    asm(".text\n.global " #name "\n.type " #name ", %function\n" #name ":\n mov " reg ", sp\n b " #target "\n")
VARIADIC(s_printf, v_printf, "x1");
VARIADIC(s_fprintf, v_fprintf, "x2");
VARIADIC(s_snprintf, v_snprintf, "x3");
VARIADIC(s_sprintf, v_sprintf, "x2");
VARIADIC(s_snprintf_chk, v_snprintf_chk, "x5");
VARIADIC(s_sprintf_chk, v_sprintf_chk, "x4");
VARIADIC(s_asprintf, v_asprintf, "x2");
VARIADIC(s_dprintf, v_dprintf, "x2");
VARIADIC(s_open, v_open, "x2");
VARIADIC(s_fcntl, v_fcntl, "x2");
int s_chkstk(void);
asm(".text\n.global s_chkstk\n.type s_chkstk, %function\ns_chkstk:\n ret\n");

/* --- files and memory -------------------------------------------------------------------------------------------- */

static int *s_error(void) {
    if (errno == EAGAIN) errno = 35;
    return &errno;
}

int v_open(const char *path, int flags, const uint64_t *arg) {
    int f = flags & 3;
    if (flags & 0x4) f |= O_NONBLOCK;
    if (flags & 0x8) f |= O_APPEND;
    if (flags & 0x200) f |= O_CREAT;
    if (flags & 0x400) f |= O_TRUNC;
    if (flags & 0x800) f |= O_EXCL;
    if (flags & 0x1000000) f |= O_CLOEXEC;
    int fd = open(path, f, flags & 0x200 ? (int)*arg : 0);
    TRACE("open %s -> %d", path, fd);
    return fd;
}

int v_fcntl(int fd, int command, const uint64_t *arg) {
    switch (command) {
    case 0: return fcntl(fd, F_DUPFD, (int)*arg);
    case 1: case 2: return fcntl(fd, command, (int)*arg);
    case 3: return (fcntl(fd, F_GETFL) & 3);
    case 50: { /* F_GETPATH */
        char link[64];
        snprintf(link, sizeof link, "/proc/self/fd/%d", fd);
        ssize_t n = readlink(link, (char *)*arg, 1023);
        if (n < 0) return -1;
        ((char *)*arg)[n] = 0;
        return 0;
    }
    case 42: case 44: case 45: case 48: case 51: return 0; /* hints about storage */
    }
    TRACE("fcntl %d isn't supported", command);
    errno = EINVAL;
    return -1;
}

static int convert(int result, const struct stat *s, uint8_t *to) {
    if (result) return result;
    memset(to, 0, 144);
#define FIELD(offset, type, value) do { type x = (type)(value); memcpy(to + offset, &x, sizeof x); } while (0)
    FIELD(0, int32_t, s->st_dev); FIELD(4, uint16_t, s->st_mode); FIELD(6, uint16_t, s->st_nlink);
    FIELD(8, uint64_t, s->st_ino); FIELD(16, uint32_t, s->st_uid); FIELD(20, uint32_t, s->st_gid);
    FIELD(24, int32_t, s->st_rdev);
    memcpy(to + 32, &s->st_atim, 16); memcpy(to + 48, &s->st_mtim, 16); memcpy(to + 64, &s->st_ctim, 16); memcpy(to + 80, &s->st_mtim, 16);
    FIELD(96, int64_t, s->st_size); FIELD(104, int64_t, s->st_blocks); FIELD(112, int32_t, s->st_blksize);
    return 0;
}
static int s_fstat(int fd, void *to) { struct stat s; return convert(fstat(fd, &s), &s, to); }
static int s_stat(const char *path, void *to) { struct stat s; return convert(stat(path, &s), &s, to); }
static int s_lstat(const char *path, void *to) { struct stat s; return convert(lstat(path, &s), &s, to); }

static void *s_mmap(void *address, size_t length, int prot, int flags, int fd, off_t offset) {
    int f = flags & 0x13;                       /* shared, private, fixed */
    if (flags & 0x1000) { f |= MAP_ANONYMOUS; fd = -1; }
    if (flags & 0x40) f |= MAP_NORESERVE;
    if (f & MAP_FIXED) return mmap(address, length, prot, f, fd, offset);
    length = (length + PAGE - 1) & ~(PAGE - 1); /* programs count on 16 KB pages */
    uint8_t *room = mmap(address, length + PAGE, PROT_NONE, MAP_PRIVATE | MAP_ANONYMOUS | MAP_NORESERVE, -1, 0);
    if (room == MAP_FAILED) return room;
    uint8_t *start = (uint8_t *)(((uint64_t)room + PAGE - 1) & ~(PAGE - 1));
    if (start > room) munmap(room, start - room);
    if (room + PAGE > start) munmap(start + length, room + PAGE - start);
    void *result = mmap(start, length, prot, f | MAP_FIXED, fd, offset);
    TRACE("mmap %zu bytes, fd %d -> %p", length, fd, result);
    return result;
}
static int s_munmap(void *p, size_t n) { return munmap(p, (n + PAGE - 1) & ~(PAGE - 1)); }
static int s_mprotect(void *p, size_t n, int prot) { return mprotect(p, (n + PAGE - 1) & ~(PAGE - 1), prot & 7); }
static int s_madvise(void *p, size_t n, int a) { (void)p; (void)n; (void)a; return 0; }
static int s_msync(void *p, size_t n, int f) { return msync(p, n, f & 1 ? MS_ASYNC : MS_SYNC); }

static void *type_malloc(size_t n, uint64_t t) { (void)t; return malloc(n); }
static void *type_calloc(size_t n, size_t s, uint64_t t) { (void)t; return calloc(n, s); }
static void *type_realloc(void *p, size_t n, uint64_t t) { (void)t; return realloc(p, n); }
static void *type_aligned(size_t a, size_t n, uint64_t t) { (void)t; void *p; return posix_memalign(&p, a < 8 ? 8 : a, n) ? NULL : p; }
static int type_posix(void **p, size_t a, size_t n, uint64_t t) { (void)t; return posix_memalign(p, a, n); }
static void *type_valloc(size_t n, uint64_t t) { return type_aligned(PAGE, n, t); }
static void *s_valloc(size_t n) { return type_aligned(PAGE, n, 0); }
static void *s_reallocf(void *p, size_t n) { void *q = realloc(p, n); if (!q) free(p); return q; }
extern size_t malloc_usable_size(void *);

static void *memcpy_chk(void *a, const void *b, size_t n, size_t m) { if (n > m) die("buffer overflow"); return memcpy(a, b, n); }
static void *memmove_chk(void *a, const void *b, size_t n, size_t m) { if (n > m) die("buffer overflow"); return memmove(a, b, n); }
static void *memset_chk(void *a, int c, size_t n, size_t m) { if (n > m) die("buffer overflow"); return memset(a, c, n); }
static size_t s_strlcpy(char *a, const char *b, size_t n) { size_t l = strlen(b); if (n) { size_t k = l < n ? l : n - 1; memcpy(a, b, k); a[k] = 0; } return l; }
static size_t s_strlcat(char *a, const char *b, size_t n) { size_t l = strnlen(a, n); return l == n ? n + strlen(b) : l + s_strlcpy(a + l, b, n - l); }
static size_t strlcpy_chk(char *a, const char *b, size_t n, size_t m) { if (n > m) die("buffer overflow"); return s_strlcpy(a, b, n); }
static size_t strlcat_chk(char *a, const char *b, size_t n, size_t m) { if (n > m) die("buffer overflow"); return s_strlcat(a, b, n); }
static char *strcpy_chk(char *a, const char *b, size_t m) { return memcpy_chk(a, b, strlen(b) + 1, m); }
static char *strcat_chk(char *a, const char *b, size_t m) { size_t l = strlen(a); strcpy_chk(a + l, b, m - l); return a; }
static char *strncpy_chk(char *a, const char *b, size_t n, size_t m) { if (n > m) die("buffer overflow"); return strncpy(a, b, n); }
static void pattern(uint8_t *to, const uint8_t *from, size_t n, size_t width) { for (size_t i = 0; i < n; i++) to[i] = from[i % width]; }
static void pattern4(void *a, const void *b, size_t n) { pattern(a, b, n, 4); }
static void pattern8(void *a, const void *b, size_t n) { pattern(a, b, n, 8); }
static void pattern16(void *a, const void *b, size_t n) { pattern(a, b, n, 16); }
static int s_memset_s(void *a, size_t m, int c, size_t n) { memset(a, c, n < m ? n : m); return n > m; }
static int s_strerror_r(int e, char *to, size_t n) { s_strlcpy(to, strerror(e), n); return 0; }

/* --- locks and threads --------------------------------------------------------------------------------------------- */

static void futex_wait(uint32_t *p, uint32_t value, const struct timespec *until) {
    syscall(SYS_futex, p, FUTEX_WAIT_BITSET_PRIVATE | (until ? FUTEX_CLOCK_REALTIME : 0), value, until, NULL, FUTEX_BITSET_MATCH_ANY);
}
static void futex_wake(uint32_t *p, int count) { syscall(SYS_futex, p, FUTEX_WAKE_PRIVATE, count, NULL, NULL, 0); }
static void lock_word(uint32_t *p) {
    uint32_t free_ = 0;
    if (__atomic_compare_exchange_n(p, &free_, 1, 0, __ATOMIC_ACQUIRE, __ATOMIC_RELAXED)) return;
    while (__atomic_exchange_n(p, 2, __ATOMIC_ACQUIRE)) futex_wait(p, 2, NULL);
}
static int try_word(uint32_t *p) { uint32_t f = 0; return __atomic_compare_exchange_n(p, &f, 1, 0, __ATOMIC_ACQUIRE, __ATOMIC_RELAXED); }
static void unlock_word(uint32_t *p) { if (__atomic_exchange_n(p, 0, __ATOMIC_RELEASE) == 2) futex_wake(p, 1); }

/* Apple's pthread_mutex_t has 64 bytes: a signature, then room of its own. Zeros after it mean "unlocked". */
struct mutex { uint64_t signature; uint32_t word, owner, depth, recursive; };
struct cond { uint64_t signature; uint32_t sequence; };
static uint32_t me(void) { static __thread uint32_t id; if (!id) id = syscall(SYS_gettid); return id; }
static int recursive(struct mutex *m) { return m->recursive || (uint32_t)m->signature == 0x32AAABA2; }
static int mutex_init(struct mutex *m, const uint32_t *attribute) {
    memset(m, 0, sizeof *m);
    m->signature = 0x32AAABA7;
    m->recursive = attribute && attribute[2] == 2;
    return 0;
}
static int mutex_lock(struct mutex *m) {
    if (recursive(m) && __atomic_load_n(&m->owner, __ATOMIC_RELAXED) == me()) { m->depth++; return 0; }
    lock_word(&m->word);
    __atomic_store_n(&m->owner, me(), __ATOMIC_RELAXED);
    return 0;
}
static int mutex_trylock(struct mutex *m) {
    if (recursive(m) && __atomic_load_n(&m->owner, __ATOMIC_RELAXED) == me()) { m->depth++; return 0; }
    if (!try_word(&m->word)) return EBUSY;
    __atomic_store_n(&m->owner, me(), __ATOMIC_RELAXED);
    return 0;
}
static int mutex_unlock(struct mutex *m) {
    if (m->depth) { m->depth--; return 0; }
    __atomic_store_n(&m->owner, 0, __ATOMIC_RELAXED);
    unlock_word(&m->word);
    return 0;
}
static int nothing(void) { return 0; }
static int attr_init(uint32_t *a) { a[0] = a[1] = a[2] = 0; return 0; }
static int attr_settype(uint32_t *a, int type) { a[2] = type; return 0; }
static int cond_init(struct cond *c, const void *a) { (void)a; memset(c, 0, sizeof *c); c->signature = 0x3CB0B1BB; return 0; }
static int cond_timedwait(struct cond *c, struct mutex *m, const struct timespec *until) {
    uint32_t seen = __atomic_load_n(&c->sequence, __ATOMIC_ACQUIRE);
    mutex_unlock(m);
    futex_wait(&c->sequence, seen, until);
    struct timespec now;
    clock_gettime(CLOCK_REALTIME, &now);
    int late = until && (now.tv_sec > until->tv_sec || (now.tv_sec == until->tv_sec && now.tv_nsec >= until->tv_nsec));
    mutex_lock(m);
    return late ? 60 : 0; /* Apple's ETIMEDOUT */
}
static int cond_wait(struct cond *c, struct mutex *m) { return cond_timedwait(c, m, NULL); }
static int cond_signal(struct cond *c) { __atomic_add_fetch(&c->sequence, 1, __ATOMIC_RELEASE); futex_wake(&c->sequence, 1); return 0; }
static int cond_broadcast(struct cond *c) { __atomic_add_fetch(&c->sequence, 1, __ATOMIC_RELEASE); futex_wake(&c->sequence, INT_MAX); return 0; }

static struct mutex once_lock = {.signature = 0x32AAABA2};
static void once(uint64_t *state, void (*function)(void *), void *context) {
    if (__atomic_load_n(state, __ATOMIC_ACQUIRE) == ~0ull) return;
    mutex_lock(&once_lock);
    if (*state != ~0ull) { PLAIN(function)(context); __atomic_store_n(state, ~0ull, __ATOMIC_RELEASE); }
    mutex_unlock(&once_lock);
}
static void run_void(void *f) { ((void (*)(void))f)(); }
static int s_pthread_once(uint64_t *state, void (*f)(void)) { once(state, run_void, (void *)PLAIN(f)); return 0; }
struct block { void *isa; int flags, reserved; void (*invoke)(); };
static void s_dispatch_once(uint64_t *state, struct block *b) { once(state, (void (*)(void *))b->invoke, b); }
static void s_dispatch_once_f(uint64_t *state, void *c, void (*f)(void *)) { once(state, f, c); }
static void s_dispatch_apply(size_t n, void *q, struct block *b) { (void)q; for (size_t i = 0; i < n; i++) PLAIN(b->invoke)(b, i); }
static void s_dispatch_apply_f(size_t n, void *q, void *c, void (*f)(void *, size_t)) { (void)q; for (size_t i = 0; i < n; i++) PLAIN(f)(c, i); }

struct start { void *(*function)(void *); void *argument; };
static void *run_thread(void *p) { struct start s = *(struct start *)p; free(p); return s.function(s.argument); }
static int s_pthread_create(pthread_t *t, const uint64_t *attribute, void *(*function)(void *), void *argument) {
    struct start *s = malloc(sizeof *s);
    *s = (struct start){PLAIN(function), argument};
    pthread_attr_t a;
    pthread_attr_init(&a);
    pthread_attr_setstacksize(&a, attribute && attribute[1] > 1 << 23 ? attribute[1] : 1 << 23);
    int result = pthread_create(t, &a, run_thread, s);
    pthread_attr_destroy(&a);
    return result;
}
static int thread_attr_init(uint64_t *a) { memset(a, 0, 64); a[0] = 0x54485241; return 0; }
static int thread_attr_stack(uint64_t *a, size_t n) { a[1] = n; return 0; }
static int s_key_create(uint64_t *key, void (*f)(void *)) { pthread_key_t k; int r = pthread_key_create(&k, f ? PLAIN(f) : NULL); *key = k; return r; }
static int s_setspecific(uint64_t key, const void *v) { return pthread_setspecific(key, v); }
static void *s_getspecific(uint64_t key) { return pthread_getspecific(key); }
static int s_setname(const char *n) { (void)n; return 0; }
static int s_main_np(void) { return getpid() == (int)me(); }

/* --- the system -------------------------------------------------------------------------------------------------------- */

static long s_sysconf(int name) {
    switch (name) {
    case 29: return PAGE;
    case 57: case 58: return sysconf(_SC_NPROCESSORS_ONLN);
    case 200: return sysconf(_SC_PHYS_PAGES) * sysconf(_SC_PAGESIZE) / PAGE;
    }
    TRACE("sysconf %d isn't known", name);
    errno = EINVAL;
    return -1;
}
static int s_sysctlbyname(const char *name, void *to, size_t *size, void *new_, size_t new_size) {
    (void)new_; (void)new_size;
    uint64_t v;
    if (!strcmp(name, "hw.ncpu") || !strcmp(name, "hw.activecpu") || !strcmp(name, "hw.logicalcpu") || !strcmp(name, "hw.physicalcpu"))
        v = sysconf(_SC_NPROCESSORS_ONLN);
    else if (!strcmp(name, "hw.pagesize")) v = PAGE;
    else if (!strcmp(name, "hw.memsize")) v = (uint64_t)sysconf(_SC_PHYS_PAGES) * sysconf(_SC_PAGESIZE);
    else { fprintf(stderr, "machorun: sysctl %s isn't known\n", name); errno = ENOENT; return -1; }
    size_t n = to && size && *size < 8 ? *size : 8;
    if (to) memcpy(to, &v, n);
    if (size) *size = n;
    return 0;
}
static int s_getpagesize(void) { return PAGE; }
static uint64_t s_absolute(void) { struct timespec t; clock_gettime(CLOCK_MONOTONIC, &t); return t.tv_sec * 1000000000ull + t.tv_nsec; }
static int s_timebase(uint32_t *to) { to[0] = to[1] = 1; return 0; }
static int s_clock_gettime(int clock, struct timespec *t) { return clock_gettime(clock == 0 ? CLOCK_REALTIME : clock == 12 ? CLOCK_PROCESS_CPUTIME_ID : clock == 16 ? CLOCK_THREAD_CPUTIME_ID : CLOCK_MONOTONIC, t); }
static uint64_t s_clock_nsec(int clock) { struct timespec t; s_clock_gettime(clock, &t); return t.tv_sec * 1000000000ull + t.tv_nsec; }
static void s_random_buf(void *to, size_t n) { for (size_t i = 0; i < n; i += 256) if (getentropy((char *)to + i, n - i < 256 ? n - i : 256)) die("no random numbers"); }
static uint32_t s_random(void) { uint32_t v; s_random_buf(&v, 4); return v; }
static const char *s_progname(void) { return program_name; }
static void s_assert(const char *function, const char *file, int line, const char *what) { die("assertion failed: %s (%s, %s:%d)", what, function ? function : "?", file, line); }
static void s_abort(void) { die("the program called abort()"); }
static void s_reason(uint32_t space, uint64_t code, const char *reason, uint64_t flags) { (void)flags; die("the program gave up: %s (%u, %llu)", reason ? reason : "?", space, (unsigned long long)code); }
static void s_payload(uint32_t space, uint64_t code, void *p, uint32_t n, const char *reason, uint64_t flags) { (void)p; (void)n; s_reason(space, code, reason, flags); }
static void s_stack(void) { die("the program's stack was overwritten"); }
static int s_cxa_atexit(void (*f)(void *), void *a, void *d) { (void)f; (void)a; (void)d; return 0; } /* the process ends anyway */
static int s_atexit(void (*f)(void)) { return atexit(PLAIN(f)); }
static void s_qsort(void *b, size_t n, size_t s, int (*f)(const void *, const void *)) { qsort(b, n, s, PLAIN(f)); }
static void *s_bsearch(const void *k, const void *b, size_t n, size_t s, int (*f)(const void *, const void *)) { return bsearch(k, b, n, s, PLAIN(f)); }
static uint64_t zero(void) { return 0; }
static void log_message(void *image, void *log, uint8_t type, const char *format) { (void)image; (void)log; TRACE("log (%d): %s", type, format); }
static void *s_new(size_t n) { void *p = malloc(n ? n : 1); if (!p) die("out of memory"); return p; }
static void *s_new_aligned(size_t n, size_t a) { void *p = type_aligned(a, n ? n : 1, 0); if (!p) die("out of memory"); return p; }
static void s_throw(void) { die("the program threw a C++ exception"); }
static void s_virtual(void) { die("the program called a pure virtual function"); }
static int guard_acquire(uint8_t *g) { if (__atomic_load_n(g, __ATOMIC_ACQUIRE)) return 0; mutex_lock(&once_lock); if (*g) { mutex_unlock(&once_lock); return 0; } return 1; }
static void guard_release(uint8_t *g) { __atomic_store_n(g, 1, __ATOMIC_RELEASE); mutex_unlock(&once_lock); }
static void guard_abort(uint8_t *g) { (void)g; mutex_unlock(&once_lock); }

static FILE *v_stdout, *v_stderr, *v_stdin;
static uint64_t v_guard = 0x5bd1e995a7c3f200, v_page = PAGE, v_anything[64];
static uint32_t v_task = 0x203;
static uint64_t v_page_mask = PAGE - 1;
static int v_page_shift = 14;

static const struct { const char *name; void *value; } table[] = {
#define S(name) {#name, (void *)name}
#define R(name, value) {name, (void *)(value)}
    R("printf", s_printf), R("fprintf", s_fprintf), R("snprintf", s_snprintf), R("sprintf", s_sprintf), R("asprintf", s_asprintf),
    R("dprintf", s_dprintf), R("__snprintf_chk", s_snprintf_chk), R("__sprintf_chk", s_sprintf_chk), R("vprintf", v_printf),
    R("vfprintf", v_fprintf), R("vsnprintf", v_snprintf), R("vsprintf", v_sprintf), R("vasprintf", v_asprintf), R("vdprintf", v_dprintf),
    R("__vsnprintf_chk", v_snprintf_chk), R("__vsprintf_chk", v_sprintf_chk),
    S(puts), S(putchar), S(fputs), S(fputc), S(fwrite), S(fflush), S(perror),
    R("__stdoutp", &v_stdout), R("__stderrp", &v_stderr), R("__stdinp", &v_stdin),
    R("open", s_open), R("open$NOCANCEL", s_open), S(close), R("close$NOCANCEL", close), S(read), R("read$NOCANCEL", read),
    S(write), R("write$NOCANCEL", write), S(pread), S(pwrite), S(readv), S(writev), S(lseek), S(ftruncate), S(fsync), S(unlink), S(rename),
    S(access), S(dup), S(dup2), S(getcwd), S(readlink), S(realpath), S(mkdir), S(rmdir), R("realpath$DARWIN_EXTSN", realpath),
    R("fcntl", s_fcntl), R("fcntl$NOCANCEL", s_fcntl), R("fstat", s_fstat), R("stat", s_stat), R("lstat", s_lstat),
    R("fstat$INODE64", s_fstat), R("stat$INODE64", s_stat),
    R("mmap", s_mmap), R("munmap", s_munmap), R("mprotect", s_mprotect), R("madvise", s_madvise), R("posix_madvise", s_madvise), R("msync", s_msync),
    S(malloc), S(calloc), S(realloc), S(free), S(posix_memalign), S(aligned_alloc), R("valloc", s_valloc), R("reallocf", s_reallocf),
    R("malloc_size", malloc_usable_size), R("malloc_type_malloc", type_malloc), R("malloc_type_calloc", type_calloc),
    R("malloc_type_realloc", type_realloc), R("malloc_type_aligned_alloc", type_aligned), R("malloc_type_posix_memalign", type_posix),
    R("malloc_type_valloc", type_valloc), R("malloc_set_zone_name", nothing), R("malloc_default_zone", zero),
    S(memcpy), S(memmove), S(memset), S(memcmp), S(bcmp), S(memchr), S(memmem), S(bzero), R("__bzero", bzero), S(bcopy), S(strlen), S(strnlen), S(strcmp),
    S(strncmp), S(strcasecmp), S(strncasecmp), S(strcpy), S(strncpy), S(strcat), S(strncat), S(strchr), S(strrchr), S(strstr), S(strdup), S(strndup), S(strspn), S(strcspn),
    S(strtok_r), S(strsep), S(strtol), S(strtoul), S(strtoll), S(strtoull), S(strtod), S(atoi), S(atol), S(abs), S(strerror), R("strerror_r", s_strerror_r),
    S(toupper), S(tolower), S(ffs), S(ffsl), S(ffsll),
    R("strlcpy", s_strlcpy), R("strlcat", s_strlcat), R("__memcpy_chk", memcpy_chk), R("__memmove_chk", memmove_chk), R("__memset_chk", memset_chk),
    R("__strlcpy_chk", strlcpy_chk), R("__strlcat_chk", strlcat_chk), R("__strcpy_chk", strcpy_chk), R("__strcat_chk", strcat_chk), R("__strncpy_chk", strncpy_chk),
    R("memset_pattern4", pattern4), R("memset_pattern8", pattern8), R("memset_pattern16", pattern16), R("memset_s", s_memset_s),
    R("__error", s_error), S(exit), S(_exit), R("abort", s_abort), R("__assert_rtn", s_assert), R("abort_with_reason", s_reason), R("abort_with_payload", s_payload),
    R("__stack_chk_fail", s_stack), R("__stack_chk_guard", &v_guard), R("__chkstk_darwin", s_chkstk), R("atexit", s_atexit), R("__cxa_atexit", s_cxa_atexit),
    S(getenv), S(setenv), S(unsetenv), S(getpid), S(getppid), S(getuid), S(geteuid), S(getgid), S(getegid), R("issetugid", nothing), R("getprogname", s_progname), R("setprogname", nothing),
    R("getpagesize", s_getpagesize), R("sysconf", s_sysconf), R("sysctlbyname", s_sysctlbyname), R("mach_absolute_time", s_absolute), R("mach_continuous_time", s_absolute),
    R("mach_approximate_time", s_absolute), R("mach_timebase_info", s_timebase), R("clock_gettime", s_clock_gettime), R("clock_gettime_nsec_np", s_clock_nsec), S(gettimeofday), S(time), S(usleep), S(nanosleep), S(sleep),
    S(sched_yield), S(signal), S(raise), R("arc4random", s_random), R("arc4random_buf", s_random_buf), S(getentropy),
    R("sandbox_init", nothing), R("sandbox_init_with_parameters", nothing), R("sandbox_init_with_extensions", nothing), R("sandbox_free_error", nothing),
    R("setiopolicy_np", nothing), R("setpriority", nothing), R("proc_disable_cpumon", nothing), R("pthread_set_qos_class_self_np", nothing), R("qos_class_self", nothing),
    R("mach_task_self_", &v_task), R("vm_page_size", &v_page), R("vm_kernel_page_size", &v_page), R("vm_page_mask", &v_page_mask), R("vm_kernel_page_mask", &v_page_mask), R("vm_page_shift", &v_page_shift), R("vm_kernel_page_shift", &v_page_shift),
    R("os_log_create", zero), R("os_log_type_enabled", nothing), R("_os_log_impl", log_message), R("_os_log_error_impl", log_message), R("_os_log_fault_impl", log_message), R("_os_log_debug_impl", log_message),
    R("_os_log_default", v_anything), R("os_signpost_enabled", nothing), R("os_variant_has_internal_diagnostics", nothing), R("os_variant_allows_internal_security_policies", nothing),
    R("pthread_mutex_init", mutex_init), R("pthread_mutex_destroy", nothing), R("pthread_mutex_lock", mutex_lock), R("pthread_mutex_trylock", mutex_trylock), R("pthread_mutex_unlock", mutex_unlock),
    R("pthread_mutexattr_init", attr_init), R("pthread_mutexattr_settype", attr_settype), R("pthread_mutexattr_destroy", nothing),
    R("pthread_cond_init", cond_init), R("pthread_cond_destroy", nothing), R("pthread_cond_wait", cond_wait), R("pthread_cond_timedwait", cond_timedwait), R("pthread_cond_signal", cond_signal), R("pthread_cond_broadcast", cond_broadcast),
    R("pthread_once", s_pthread_once), R("pthread_create", s_pthread_create), S(pthread_join), S(pthread_detach), S(pthread_self), S(pthread_equal), R("pthread_main_np", s_main_np), R("pthread_setname_np", s_setname),
    R("pthread_attr_init", thread_attr_init), R("pthread_attr_setstacksize", thread_attr_stack), R("pthread_attr_destroy", nothing), R("pthread_attr_setdetachstate", nothing), R("pthread_attr_set_qos_class_np", nothing),
    R("pthread_key_create", s_key_create), R("pthread_setspecific", s_setspecific), R("pthread_getspecific", s_getspecific),
    R("os_unfair_lock_lock", lock_word), R("os_unfair_lock_lock_with_options", lock_word), R("os_unfair_lock_trylock", try_word), R("os_unfair_lock_unlock", unlock_word),
    R("dispatch_once", s_dispatch_once), R("dispatch_once_f", s_dispatch_once_f), R("dispatch_apply", s_dispatch_apply), R("dispatch_apply_f", s_dispatch_apply_f), R("dispatch_get_global_queue", zero), R("_dispatch_main_q", v_anything),
    R("_NSConcreteStackBlock", v_anything), R("_NSConcreteGlobalBlock", v_anything),
    R("qsort", s_qsort), R("bsearch", s_bsearch), S(floor), S(ceil), S(round), S(trunc), S(sqrt), S(log), S(log2), S(log10), S(exp), S(exp2), S(pow), S(fmod), S(ldexp), S(frexp), S(floorf), S(ceilf),
    R("_Znwm", s_new), R("_Znam", s_new), R("_ZnwmSt11align_val_t", s_new_aligned), R("_ZnamSt11align_val_t", s_new_aligned), R("_ZnwmRKSt9nothrow_t", malloc), R("_ZnamRKSt9nothrow_t", malloc),
    R("_ZdlPv", free), R("_ZdaPv", free), R("_ZdlPvm", free), R("_ZdaPvm", free), R("_ZdlPvSt11align_val_t", free), R("_ZdaPvSt11align_val_t", free), R("_ZdlPvmSt11align_val_t", free),
    R("_ZSt7nothrow", v_anything), R("_ZSt9terminatev", s_throw), R("__cxa_throw", s_throw), R("__cxa_rethrow", s_throw), R("__cxa_allocate_exception", malloc), R("__cxa_begin_catch", s_throw), R("__cxa_end_catch", s_throw), R("_Unwind_Resume", s_throw),
    R("__cxa_free_exception", free), R("__cxa_bad_cast", s_throw), R("__cxa_pure_virtual", s_virtual), R("__gxx_personality_v0", s_throw), R("__cxa_guard_acquire", guard_acquire), R("__cxa_guard_release", guard_release), R("__cxa_guard_abort", guard_abort),
    R("_ZTVN10__cxxabiv117__class_type_infoE", v_anything), R("_ZTVN10__cxxabiv120__si_class_type_infoE", v_anything), R("_ZTVN10__cxxabiv121__vmi_class_type_infoE", v_anything),
    R("_ZNSt3__15mutex4lockEv", mutex_lock), R("_ZNSt3__15mutex6unlockEv", mutex_unlock), R("_ZNSt3__15mutex8try_lockEv", mutex_trylock), R("_ZNSt3__15mutexD1Ev", nothing),
    R("_ZNSt3__122__libcpp_verbose_abortEPKcz", s_throw), R("dyld_stub_binder", s_throw),
};

void *darwin_symbol(const char *name) {
    for (size_t i = 0; i < sizeof table / sizeof *table; i++)
        if (!strcmp(table[i].name, name)) return table[i].value;
    return NULL;
}

/* macOS shows every program a read-only page about the processor. The optional features stay off, as Cortex-A76 has few. */
static void common_page(void) {
    uint8_t *page = mmap((void *)0xfffffc000, PAGE, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS | MAP_FIXED_NOREPLACE, -1, 0);
    if (page != (uint8_t *)0xfffffc000) { TRACE("no common page"); return; }
    uint64_t memory = (uint64_t)sysconf(_SC_PHYS_PAGES) * sysconf(_SC_PAGESIZE);
    memcpy(page, "commpage 64-bit", 15);
    page[0x1e] = 3;                                                /* version */
    page[0x22] = page[0x34] = page[0x35] = page[0x36] = sysconf(_SC_NPROCESSORS_ONLN);
    page[0x24] = page[0x25] = page[0x37] = 14;                     /* page shifts */
    page[0x26] = 64;                                               /* cache line */
    memcpy(page + 0x38, &memory, 8);
    mprotect(page, PAGE, PROT_READ);
}

void darwin_start(const char *program) {
    const char *slash = strrchr(program, '/');
    program_name = slash ? slash + 1 : program;
    tracing = getenv("MACHORUN_TRACE") != NULL;
    common_page();
    v_stdout = stdout;
    v_stderr = stderr;
    v_stdin = stdin;
}
