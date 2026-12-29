/* Stand-ins for Apple's translator, built for macOS on ARM without any SDK, for the builder's self-test:
 * -DLIBRARY makes libRosettaAot.dylib, without it oahd-helper. */
typedef unsigned char byte;
typedef unsigned long size;
void translate(const byte *from, byte *to, size count);
#ifdef LIBRARY
static byte key;
__attribute__((constructor)) static void prepare(void) { key = 0x5a; }
void translate(const byte *from, byte *to, size count) { for (size i = 0; i < count; i++) to[i] = from[i] ^ key; }
#else
int atoi(const char *);
long lseek(int, long, int);
long write(int, const void *, size);
void *mmap(void *, size, int, int, int, long);
int printf(const char *, ...);
int main(int count, char **argument) {
    if (count != 3) return 2;
    int in = atoi(argument[1]), out = atoi(argument[2]);
    long length = lseek(in, 0, 2);
    byte *from = mmap(0, length, 1, 2, in, 0), *to = mmap(0, length, 3, 0x1002, -1, 0); /* Apple's MAP_ANON */
    if (from == (void *)-1 || to == (void *)-1) return 3;
    translate(from, to, length);
    printf("%ld bytes from %s\n", length, "a macOS program"); /* Apple passes these on the stack */
    return write(out, "AotCache", 8) != 8 || write(out, to, length) != length;
}
#endif
