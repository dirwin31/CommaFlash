/* Run screen.c against memory instead of a KMS device and an evdev node. */
#include "screen.c"

void gc_test_close(void) {
  for (int i = 0; i < BUFFERS; ++i) {
    free(targets[i].pixels);
    memset(&targets[i], 0, sizeof(targets[i]));
  }
  free(canvas);
  canvas = NULL;
  close_fonts();
  touch = shown = -1;
}

int gc_test_open(int width, int height, int flipped, int touch_fd) {
  gc_test_close(); /* One memory panel at a time. */
  panel_width = (uint32_t) width;
  panel_height = (uint32_t) height;
  for (int i = 0; i < BUFFERS; ++i) {
    targets[i].dumb.pitch = panel_width * 4 + 64; /* Panel rows can be padded. */
    targets[i].dumb.size = (uint64_t) targets[i].dumb.pitch * panel_height;
    targets[i].pixels = calloc(1, targets[i].dumb.size);
    if (!targets[i].pixels) return -1;
  }
  shown = 0;
  canonical_zero = flipped;
  touch = touch_fd;
  touch_slot = x = y = touching = last_touching = 0;
  x_axis = (struct input_absinfo) {.maximum = width - 1};
  y_axis = (struct input_absinfo) {.maximum = height - 1};
  if (FT_Init_FreeType(&freetype)) return -1;
  return create_canvas();
}

uint32_t gc_test_panel(int panel_x, int panel_y) {
  return ((const uint32_t *) (targets[shown].pixels + (size_t) panel_y * targets[shown].dumb.pitch))[panel_x];
}

const uint32_t *gc_test_canvas(void) { return canvas; }

int gc_test_orientation(const char *path) { return read_orientation(path); }
