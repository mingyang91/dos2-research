#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fcntl.h>
#include <sys/stat.h>
#include <unistd.h>

static bool wait_ready() {
    char path[1024];
    std::snprintf(path, sizeof(path), "%s/events.jsonl", std::getenv("DOS2_CAPTURE_DIR"));
    for (int i = 0; i < 500; ++i) {
        struct stat st{};
        if (stat(path, &st) == 0 && st.st_size > 0) return true;
        usleep(10000);
    }
    return false;
}

int main(int argc, char** argv) {
    if (argc != 4 || !wait_ready()) return 2;
    char buffer[65536], header[16] = {}, empty[16] = {};
    FILE* source = std::fopen(argv[1], "rb");
    FILE* target = std::fopen(argv[2], "wb");
    if (!source || !target || std::fread(header, 1, sizeof(header), source) != sizeof(header)) return 3;
    if (std::fwrite(empty, 1, sizeof(empty), target) != sizeof(empty)) return 4;
    size_t count;
    while ((count = std::fread(buffer, 1, sizeof(buffer), source)) != 0)
        if (std::fwrite(buffer, 1, count, target) != count) return 5;
    if (std::fseek(target, 0, SEEK_SET) != 0 || std::fwrite(header, 1, sizeof(header), target) != sizeof(header)) return 6;
    if (std::fclose(source) != 0 || std::fclose(target) != 0) return 7;
    int in = open(argv[1], O_RDONLY), out = open(argv[3], O_CREAT | O_TRUNC | O_WRONLY, 0600);
    if (in < 0 || out < 0) return 8;
    ssize_t bytes;
    while ((bytes = read(in, buffer, sizeof(buffer))) > 0) {
        ssize_t done = 0;
        while (done < bytes) {
            const ssize_t written = write(out, buffer + done, static_cast<size_t>(bytes - done));
            if (written <= 0) return 9;
            done += written;
        }
    }
    if (bytes < 0 || lseek(out, 0, SEEK_SET) != 0 || write(out, header, sizeof(header)) != sizeof(header)) return 10;
    if (close(in) != 0 || close(out) != 0) return 11;
    std::puts("Completed stdio and descriptor saves with header backfills");
    return 0;
}