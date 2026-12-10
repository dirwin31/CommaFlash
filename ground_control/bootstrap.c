#define _GNU_SOURCE
#include <errno.h>
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/mman.h>
#include <unistd.h>

extern const unsigned char _binary_payload_pyz_start[];
extern const unsigned char _binary_payload_pyz_end[];

int main(int argc, char **argv) {
#ifdef GC_REQUIRE_ROOT
  if (geteuid() != 0) {
    char *installer = realpath("/proc/self/exe", NULL);
    char **elevate = calloc((size_t) argc + 4, sizeof(char *));
    if (!installer || !elevate) {
      perror("Could not resolve the Ground Control installer");
      return EXIT_FAILURE;
    }
    elevate[0] = "/usr/bin/sudo";
    elevate[1] = "-n";
    elevate[2] = "--";
    elevate[3] = installer;
    for (int i = 1; i < argc; ++i) {
      elevate[i + 3] = argv[i];
    }
    execv(elevate[0], elevate);
    perror("Could not start the Ground Control service");
    return EXIT_FAILURE;
  }
#endif
  int payload = memfd_create("ground-control.pyz", 0);
  if (payload == -1) {
    perror("Could not load Ground Control");
    return EXIT_FAILURE;
  }

  const unsigned char *buffer = _binary_payload_pyz_start;
  while (buffer != _binary_payload_pyz_end) {
    ptrdiff_t remaining = _binary_payload_pyz_end - buffer;
    size_t chunk = remaining > 1024 * 1024 ? 1024 * 1024 : (size_t) remaining;
    ssize_t written = write(payload, buffer, chunk);
    if (written < 0 && errno == EINTR) {
      continue;
    }
    if (written <= 0) {
      perror("Could not load Ground Control");
      return EXIT_FAILURE;
    }
    buffer += written;
  }

  char archive[64];
  snprintf(archive, sizeof(archive), "/proc/self/fd/%d", payload);
  const char *venv = "/usr/local/venv/bin/python3";
  const char *system = "/usr/bin/python3";
  const char *python = access(venv, X_OK) == 0 ? venv : system;
  char **arguments = calloc((size_t) argc + 3, sizeof(char *));
  if (!arguments) {
    perror("Could not allocate Python arguments");
    return EXIT_FAILURE;
  }
  arguments[0] = (char *) python;
  arguments[1] = "-I";
  arguments[2] = archive;
  for (int i = 1; i < argc; ++i) {
    arguments[i + 2] = argv[i];
  }
  execv(python, arguments);
  perror("Could not start Ground Control");
  return EXIT_FAILURE;
}
