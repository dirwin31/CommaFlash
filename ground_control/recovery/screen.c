/* A small KMS framebuffer and evdev reader for the independent recovery UI. */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <ft2build.h>
#include FT_FREETYPE_H
#include <linux/input.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <unistd.h>
#include <xf86drm.h>
#include <xf86drmMode.h>

static int card = -1;
static int touch = -1;
static uint32_t framebuffer;
static uint32_t crtc;
static uint32_t connector;
static struct drm_mode_create_dumb buffer;
static drmModeCrtc *previous;
static uint8_t *pixels;
static uint8_t *shadow;
static FT_Library freetype;
static FT_Face font;
static struct input_absinfo x_axis, y_axis;
static int touch_slot;
static int x, y, touching, last_touching;

int gc_width(void) { return (int) buffer.width; }
int gc_height(void) { return (int) buffer.height; }

void gc_close(void) {
  if (previous && previous->mode_valid)
    drmModeSetCrtc(card, previous->crtc_id, previous->buffer_id, previous->x, previous->y,
                   &connector, 1, &previous->mode);
  if (previous) drmModeFreeCrtc(previous);
  if (shadow) free(shadow);
  if (pixels) munmap(pixels, buffer.size);
  if (framebuffer) drmModeRmFB(card, framebuffer);
  if (buffer.handle) {
    struct drm_mode_destroy_dumb destroy = {.handle = buffer.handle};
    drmIoctl(card, DRM_IOCTL_MODE_DESTROY_DUMB, &destroy);
  }
  if (touch >= 0) close(touch);
  if (card >= 0) close(card);
  if (font) FT_Done_Face(font);
  if (freetype) FT_Done_FreeType(freetype);
}

static int find_panel(drmModeModeInfo *mode) {
  drmModeRes *resources = drmModeGetResources(card);
  if (!resources) return -1;
  for (int i = 0; i < resources->count_connectors && !crtc; ++i) {
    drmModeConnector *panel = drmModeGetConnector(card, resources->connectors[i]);
    if (!panel) continue;
    if (panel->connector_type == DRM_MODE_CONNECTOR_DSI && panel->connection == DRM_MODE_CONNECTED &&
        panel->count_modes > 0) {
      for (int j = 0; j < panel->count_encoders && !crtc; ++j) {
        drmModeEncoder *encoder = drmModeGetEncoder(card, panel->encoders[j]);
        if (!encoder) continue;
        for (int k = 0; k < resources->count_crtcs && k < 32; ++k) {
          if (encoder->possible_crtcs & (1u << k)) {
            crtc = resources->crtcs[k];
            if (crtc == encoder->crtc_id) break;
          }
        }
        drmModeFreeEncoder(encoder);
      }
      if (crtc) {
        connector = panel->connector_id;
        *mode = panel->modes[0];
      }
    }
    drmModeFreeConnector(panel);
  }
  drmModeFreeResources(resources);
  return crtc ? 0 : -1;
}

int gc_open(const char *card_path, const char *input_path, const char *font_path, int borrowed_card) {
  drmModeModeInfo mode;
  card = borrowed_card >= 0 ? fcntl(borrowed_card, F_DUPFD_CLOEXEC, 0) : open(card_path, O_RDWR | O_CLOEXEC);
  if (card < 0 || find_panel(&mode) < 0) return -1;
  if (FT_Init_FreeType(&freetype) || FT_New_Face(freetype, font_path, 0, &font)) return -2;
  touch = open(input_path, O_RDONLY | O_NONBLOCK | O_CLOEXEC);
  if (touch < 0 || ioctl(touch, EVIOCGABS(ABS_MT_POSITION_X), &x_axis) < 0 ||
      ioctl(touch, EVIOCGABS(ABS_MT_POSITION_Y), &y_axis) < 0 ||
      x_axis.maximum <= x_axis.minimum || y_axis.maximum <= y_axis.minimum) return -3;

  buffer.width = mode.hdisplay;
  buffer.height = mode.vdisplay;
  buffer.bpp = 32;
  if (drmIoctl(card, DRM_IOCTL_MODE_CREATE_DUMB, &buffer) < 0) return -4;
  if (drmModeAddFB(card, buffer.width, buffer.height, 24, 32, buffer.pitch, buffer.handle, &framebuffer) < 0)
    return -4;
  struct drm_mode_map_dumb map = {.handle = buffer.handle};
  if (drmIoctl(card, DRM_IOCTL_MODE_MAP_DUMB, &map) < 0) return -4;
  void *mapped = mmap(NULL, buffer.size, PROT_READ | PROT_WRITE, MAP_SHARED, card, (off_t) map.offset);
  if (mapped == MAP_FAILED) return -4;
  pixels = mapped;
  shadow = calloc(1, buffer.size);
  if (!shadow) return -4;
  previous = drmModeGetCrtc(card, crtc);
  return drmModeSetCrtc(card, crtc, framebuffer, 0, 0, &connector, 1, &mode) < 0 ? -4 : 0;
}

static uint32_t *pixel(int left, int top) {
  return (uint32_t *) (shadow + (size_t) top * buffer.pitch) + left;
}

void gc_rect(int left, int top, int width, int height, uint32_t color) {
  int right = left + width < gc_width() ? left + width : gc_width();
  int bottom = top + height < gc_height() ? top + height : gc_height();
  for (int row = top < 0 ? 0 : top; row < bottom; ++row)
    for (int col = left < 0 ? 0 : left; col < right; ++col)
      *pixel(col, row) = color;
}

static uint32_t blend(uint32_t foreground, uint32_t background, unsigned alpha) {
  uint32_t color = 0;
  for (unsigned shift = 0; shift < 24; shift += 8) {
    unsigned f = (foreground >> shift) & 255u;
    unsigned b = (background >> shift) & 255u;
    color |= ((f * alpha + b * (255u - alpha) + 127u) / 255u) << shift;
  }
  return color;
}

void gc_text(int left, int baseline, int size, const char *text, uint32_t color) {
  if (FT_Set_Pixel_Sizes(font, 0, (FT_UInt) size)) return;
  for (const unsigned char *character = (const unsigned char *) text; *character; ++character) {
    if (FT_Load_Char(font, *character, FT_LOAD_RENDER)) continue;
    FT_GlyphSlot glyph = font->glyph;
    int start_x = left + glyph->bitmap_left;
    int start_y = baseline - glyph->bitmap_top;
    if (glyph->bitmap.pixel_mode == FT_PIXEL_MODE_GRAY && glyph->bitmap.pitch >= 0) {
      for (unsigned row = 0; row < glyph->bitmap.rows; ++row) {
        int y_pos = start_y + (int) row;
        if (y_pos < 0 || y_pos >= gc_height()) continue;
        for (unsigned col = 0; col < glyph->bitmap.width; ++col) {
          int x_pos = start_x + (int) col;
          if (x_pos < 0 || x_pos >= gc_width()) continue;
          uint32_t *destination = pixel(x_pos, y_pos);
          *destination = blend(color, *destination, glyph->bitmap.buffer[row * (unsigned) glyph->bitmap.pitch + col]);
        }
      }
    }
    left += (int) (glyph->advance.x >> 6);
    if (left >= gc_width()) break;
  }
}

void gc_present(void) {
  memcpy(pixels, shadow, buffer.size);
}

int gc_touch(int *left, int *top) {
  struct input_event event;
  while (read(touch, &event, sizeof(event)) == sizeof(event)) {
    if (event.type == EV_ABS && event.code == ABS_MT_SLOT) {
      touch_slot = event.value;
    } else if (event.type == EV_ABS && touch_slot == 0) {
      if (event.code == ABS_MT_TRACKING_ID) touching = event.value >= 0;
      if (event.code == ABS_MT_POSITION_X) x = event.value;
      if (event.code == ABS_MT_POSITION_Y) y = event.value;
    } else if (event.type == EV_SYN && event.code == SYN_REPORT && (touching || last_touching)) {
      *left = (int) ((int64_t) (x - x_axis.minimum) * (gc_width() - 1) / (x_axis.maximum - x_axis.minimum));
      *top = (int) ((int64_t) (y - y_axis.minimum) * (gc_height() - 1) / (y_axis.maximum - y_axis.minimum));
      int state = touching ? (last_touching ? 2 : 1) : 3;
      last_touching = touching;
      return state;
    }
  }
  return 0;
}
