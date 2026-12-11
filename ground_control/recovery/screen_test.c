/* Run screen.c against memory instead of a KMS device and an evdev node. */
#include "screen.c"

void gc_test_close(void) {
  free(pixels);
  free(canvas);
  pixels = NULL;
  canvas = NULL;
  if (font) FT_Done_Face(font);
  if (freetype) FT_Done_FreeType(freetype);
  font = NULL;
  freetype = NULL;
  touch = -1;
}

int gc_test_open(int panel_width, int panel_height, int flipped, const char *font_path, int touch_fd) {
  buffer.width = (uint32_t) panel_width;
  buffer.height = (uint32_t) panel_height;
  buffer.pitch = buffer.width * 4 + 64; /* Panel rows can be padded. */
  buffer.size = (uint64_t) buffer.pitch * buffer.height;
  canonical_zero = flipped;
  touch = touch_fd;
  touch_slot = x = y = touching = last_touching = 0;
  x_axis = (struct input_absinfo) {.maximum = panel_width - 1};
  y_axis = (struct input_absinfo) {.maximum = panel_height - 1};
  pixels = calloc(1, buffer.size);
  if (!pixels || FT_Init_FreeType(&freetype) || FT_New_Face(freetype, font_path, 0, &font)) return -1;
  return create_canvas();
}

uint32_t gc_test_panel(int panel_x, int panel_y) {
  return ((const uint32_t *) (pixels + (size_t) panel_y * buffer.pitch))[panel_x];
}

const uint32_t *gc_test_canvas(void) { return canvas; }

int gc_test_orientation(const char *path) { return read_orientation(path); }
