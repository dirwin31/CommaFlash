/* A small KMS and evdev library for the Ground Control screens. */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <ft2build.h>
#include FT_FREETYPE_H
#include <linux/input.h>
#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <unistd.h>
#include <xf86drm.h>
#include <xf86drmMode.h>

#define FONTS 4
#define BUFFERS 2
#define TILE 64

struct target {
  struct drm_mode_create_dumb dumb;
  uint32_t framebuffer;
  uint8_t *pixels;
};

static int card = -1;
static int objects = -1;  /* Owns our buffers, so a crash releases them. */
static int touch = -1;
static struct target targets[BUFFERS];
static int shown = -1;
static uint32_t panel_width, panel_height;
static uint32_t crtc;
static int pipe_index;
static uint32_t connector;
static drmModeModeInfo mode;
static drmModeCrtc *previous;
static uint32_t *canvas;  /* Landscape, as the owner sees the mounted device. */
static int canvas_width, canvas_height;
static int clip_left, clip_top, clip_right, clip_bottom;
static int canonical_zero;
static FT_Library freetype;
static FT_Face fonts[FONTS];
static int font_sizes[FONTS];
static struct input_absinfo x_axis, y_axis;
static int touch_slot;
static int x, y, touching, last_touching;

int gc_width(void) { return canvas_width; }
int gc_height(void) { return canvas_height; }

/*
 * comma panels scan out in portrait and are mounted landscape. Boards whose som_id is 1 are turned the other way.
 * These two transforms match comma's display driver:
 * https://github.com/commaai/raylib/blob/eed079308644246c9655b74422c1a4cec26d65c1/src/platforms/rcore_comma.c
 */
static void from_panel(int panel_x, int panel_y, int *left, int *top) {
  *left = canonical_zero ? (int) panel_height - 1 - panel_y : panel_y;
  *top = canonical_zero ? panel_x : (int) panel_width - 1 - panel_x;
}

static int read_orientation(const char *path) {
  FILE *source = fopen(path, "r");
  if (!source) return 0;
  int origin = 0;
  int read = fscanf(source, "%d", &origin);
  fclose(source);
  return read == 1 ? origin == 1 : -1;
}

void gc_clip(int left, int top, int width, int height) {
  clip_left = left < 0 ? 0 : left;
  clip_top = top < 0 ? 0 : top;
  clip_right = width < 0 || left + width > canvas_width ? canvas_width : left + width;
  clip_bottom = height < 0 || top + height > canvas_height ? canvas_height : top + height;
}

static int create_canvas(void) {
  canvas_width = (int) panel_height;
  canvas_height = (int) panel_width;
  canvas = calloc((size_t) canvas_width * (size_t) canvas_height, sizeof(*canvas));
  gc_clip(0, 0, -1, -1);
  return canvas ? 0 : -1;
}

static void close_fonts(void) {
  for (int i = 0; i < FONTS; ++i) {
    if (fonts[i]) FT_Done_Face(fonts[i]);
    fonts[i] = NULL;
    font_sizes[i] = 0;
  }
  if (freetype) FT_Done_FreeType(freetype);
  freetype = NULL;
}

void gc_close(void) {
  if (previous && previous->mode_valid)
    drmModeSetCrtc(card, previous->crtc_id, previous->buffer_id, previous->x, previous->y,
                   &connector, 1, &previous->mode);
  if (previous) drmModeFreeCrtc(previous);
  previous = NULL;
  free(canvas);
  canvas = NULL;
  for (int i = 0; i < BUFFERS; ++i) {
    struct target *target = &targets[i];
    if (target->pixels) munmap(target->pixels, target->dumb.size);
    if (target->framebuffer) drmModeRmFB(objects, target->framebuffer);
    if (target->dumb.handle) {
      struct drm_mode_destroy_dumb destroy = {.handle = target->dumb.handle};
      drmIoctl(objects, DRM_IOCTL_MODE_DESTROY_DUMB, &destroy);
    }
    memset(target, 0, sizeof(*target));
  }
  if (touch >= 0) close(touch);
  if (objects >= 0 && objects != card) close(objects);
  if (card >= 0) close(card);
  touch = objects = card = shown = -1;
  crtc = 0;
  close_fonts();
}

static int find_panel(void) {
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
            pipe_index = k;
            if (crtc == encoder->crtc_id) break;
          }
        }
        drmModeFreeEncoder(encoder);
      }
      if (crtc) {
        connector = panel->connector_id;
        mode = panel->modes[0];
      }
    }
    drmModeFreeConnector(panel);
  }
  drmModeFreeResources(resources);
  return crtc ? 0 : -1;
}

static int create_target(struct target *target) {
  target->dumb.width = panel_width;
  target->dumb.height = panel_height;
  target->dumb.bpp = 32;
  if (drmIoctl(objects, DRM_IOCTL_MODE_CREATE_DUMB, &target->dumb) < 0) return -1;
  if (drmModeAddFB(objects, panel_width, panel_height, 24, 32, target->dumb.pitch, target->dumb.handle,
                   &target->framebuffer) < 0) return -1;
  struct drm_mode_map_dumb map = {.handle = target->dumb.handle};
  if (drmIoctl(objects, DRM_IOCTL_MODE_MAP_DUMB, &map) < 0) return -1;
  void *mapped = mmap(NULL, target->dumb.size, PROT_READ | PROT_WRITE, MAP_SHARED, objects, (off_t) map.offset);
  if (mapped == MAP_FAILED) return -1;
  target->pixels = mapped;
  return 0;
}

/* AGNOS lends its DRM master file. Buffers go on our own authenticated file, as comma's driver does. */
static int open_objects(const char *card_path, int borrowed_card) {
  if (borrowed_card < 0) return card;
  int own = open(card_path, O_RDWR | O_CLOEXEC);
  drm_magic_t magic;
  if (own >= 0 && drmGetMagic(own, &magic) == 0 && drmAuthMagic(card, magic) == 0) return own;
  if (own >= 0) close(own);
  return -1;
}

static int start_freetype(void) {
  return freetype || !FT_Init_FreeType(&freetype) ? 0 : -1;
}

int gc_open(const char *card_path, const char *input_path, int borrowed_card) {
  card = borrowed_card >= 0 ? fcntl(borrowed_card, F_DUPFD_CLOEXEC, 0) : open(card_path, O_RDWR | O_CLOEXEC);
  if (card < 0 || find_panel() < 0) return -1;
  if (start_freetype()) return -2;
  touch = open(input_path, O_RDONLY | O_NONBLOCK | O_CLOEXEC);
  if (touch < 0 || ioctl(touch, EVIOCGABS(ABS_MT_POSITION_X), &x_axis) < 0 ||
      ioctl(touch, EVIOCGABS(ABS_MT_POSITION_Y), &y_axis) < 0 ||
      x_axis.maximum <= x_axis.minimum || y_axis.maximum <= y_axis.minimum) return -3;
  /* The kernel only reports a coordinate when it changes. */
  x = x_axis.value;
  y = y_axis.value;
  touch_slot = touching = last_touching = 0;

  panel_width = mode.hdisplay;
  panel_height = mode.vdisplay;
  objects = open_objects(card_path, borrowed_card);
  if (objects < 0) return -4;
  for (int i = 0; i < BUFFERS; ++i)
    if (create_target(&targets[i]) < 0) return -4;
  canonical_zero = read_orientation("/sys/devices/platform/vendor/vendor:gpio-som-id/som_id");
  if (canonical_zero < 0 || create_canvas() < 0) return -4;
  previous = drmModeGetCrtc(card, crtc);
  shown = 0;
  return drmModeSetCrtc(card, crtc, targets[0].framebuffer, 0, 0, &connector, 1, &mode) < 0 ? -4 : 0;
}

int gc_font(int index, const char *path) {
  if (index < 0 || index >= FONTS || fonts[index] || start_freetype()) return -1;
  return FT_New_Face(freetype, path, 0, &fonts[index]) ? -1 : 0;
}

static uint32_t *pixel(int left, int top) {
  return canvas + (size_t) top * (size_t) canvas_width + left;
}

static uint32_t blend(uint32_t foreground, uint32_t background, unsigned alpha) {
  unsigned inverse = 255u - alpha;
  uint32_t red_blue = (foreground & 0xff00ffu) * alpha + (background & 0xff00ffu) * inverse + 0x800080u;
  uint32_t green = (foreground & 0x00ff00u) * alpha + (background & 0x00ff00u) * inverse + 0x008000u;
  red_blue = ((red_blue + ((red_blue >> 8) & 0xff00ffu)) >> 8) & 0xff00ffu;
  green = ((green + ((green >> 8) & 0x00ff00u)) >> 8) & 0x00ff00u;
  return red_blue | green;
}

static void mix(uint32_t *destination, uint32_t color, unsigned alpha) {
  if (alpha >= 255u) *destination = color;
  else if (alpha) *destination = blend(color, *destination, alpha);
}

static void bounds(int left, int top, int width, int height, int *x0, int *y0, int *x1, int *y1) {
  *x0 = left > clip_left ? left : clip_left;
  *y0 = top > clip_top ? top : clip_top;
  *x1 = left + width < clip_right ? left + width : clip_right;
  *y1 = top + height < clip_bottom ? top + height : clip_bottom;
}

void gc_rect(int left, int top, int width, int height, uint32_t color, int alpha) {
  int x0, y0, x1, y1;
  bounds(left, top, width, height, &x0, &y0, &x1, &y1);
  for (int row = y0; row < y1; ++row) {
    uint32_t *line = pixel(0, row);
    for (int col = x0; col < x1; ++col) mix(line + col, color, (unsigned) alpha);
  }
}

/* A three-pixel stroke with round caps for the 536 x 240 panel's line icons. */
void gc_line(int x, int y, int end_x, int end_y, uint32_t color) {
  int left, top, right, bottom;
  bounds((x < end_x ? x : end_x) - 2, (y < end_y ? y : end_y) - 2,
         abs(x - end_x) + 5, abs(y - end_y) + 5, &left, &top, &right, &bottom);
  float dx = end_x - x, dy = end_y - y, length2 = dx * dx + dy * dy;
  for (int row = top; row < bottom; ++row) {
    for (int col = left; col < right; ++col) {
      float u = col - x, v = row - y;
      float t = length2 ? (dx * u + dy * v) / length2 : 0;
      t = fminf(1, fmaxf(0, t));
      u -= t * dx;
      v -= t * dy;
      float coverage = 2 - sqrtf(u * u + v * v);
      if (coverage > 0) mix(pixel(col, row), color, (unsigned)(255 * fminf(coverage, 1)));
    }
  }
}

void gc_round(int left, int top, int width, int height, int radius, uint32_t color, int alpha) {
  if (radius * 2 > width) radius = width / 2;
  if (radius * 2 > height) radius = height / 2;
  if (radius <= 0) {
    gc_rect(left, top, width, height, color, alpha);
    return;
  }
  gc_rect(left, top + radius, width, height - 2 * radius, color, alpha);
  gc_rect(left + radius, top, width - 2 * radius, radius, color, alpha);
  gc_rect(left + radius, top + height - radius, width - 2 * radius, radius, color, alpha);
  for (int row = 0; row < radius; ++row) {
    for (int col = 0; col < radius; ++col) {
      float dx = (float) radius - (float) col - 0.5f, dy = (float) radius - (float) row - 0.5f;
      float coverage = (float) radius + 0.5f - sqrtf(dx * dx + dy * dy);
      if (coverage <= 0) continue;
      unsigned value = (unsigned) ((coverage < 1 ? coverage : 1) * (float) alpha);
      int xs[2] = {left + col, left + width - 1 - col};
      int ys[2] = {top + row, top + height - 1 - row};
      for (int i = 0; i < 4; ++i) {
        int px = xs[i & 1], py = ys[i >> 1];
        if (px >= clip_left && px < clip_right && py >= clip_top && py < clip_bottom)
          mix(pixel(px, py), color, value);
      }
    }
  }
}

/* A soft round shadow that fades out towards its edge. */
void gc_glow(int center_x, int center_y, int radius, uint32_t color, int alpha) {
  if (radius <= 0) return;
  int x0, y0, x1, y1;
  bounds(center_x - radius, center_y - radius, 2 * radius, 2 * radius, &x0, &y0, &x1, &y1);
  for (int row = y0; row < y1; ++row) {
    for (int col = x0; col < x1; ++col) {
      float dx = (float) (col - center_x), dy = (float) (row - center_y);
      float strength = 1.0f - sqrtf(dx * dx + dy * dy) / (float) radius;
      if (strength > 0) mix(pixel(col, row), color, (unsigned) (strength * (float) alpha));
    }
  }
}

/* image holds width * height little-endian 0xAARRGGBB pixels. */
void gc_image(int left, int top, int width, int height, const uint32_t *image, int alpha) {
  int x0, y0, x1, y1;
  bounds(left, top, width, height, &x0, &y0, &x1, &y1);
  for (int row = y0; row < y1; ++row) {
    const uint32_t *source = image + (size_t) (row - top) * (size_t) width + (x0 - left);
    uint32_t *destination = pixel(x0, row);
    for (int col = x0; col < x1; ++col, ++source, ++destination) {
      unsigned value = ((*source >> 24) * (unsigned) alpha + 127u) / 255u;
      mix(destination, *source & 0xffffffu, value);
    }
  }
}

/* size is the line height from ascender to descender, which is how openpilot's raylib text is sized. */
static FT_Face sized(int index, int size) {
  if (index < 0 || index >= FONTS || !fonts[index] || size <= 0) return NULL;
  if (font_sizes[index] != size) {
    struct FT_Size_RequestRec_ request = {.type = FT_SIZE_REQUEST_TYPE_REAL_DIM, .height = (FT_Long) size * 64};
    if (FT_Request_Size(fonts[index], &request)) return NULL;
    font_sizes[index] = size;
  }
  return fonts[index];
}

static uint32_t next_codepoint(const unsigned char **text) {
  const unsigned char *at = *text;
  uint32_t value = *at++;
  int extra = value >= 0xf0 ? 3 : value >= 0xe0 ? 2 : value >= 0xc0 ? 1 : 0;
  if (extra) value &= 0x3fu >> extra;
  while (extra-- > 0 && (*at & 0xc0) == 0x80) value = value << 6 | (uint32_t) (*at++ & 0x3f);
  *text = at;
  return value;
}

int gc_measure(int index, int size, const char *text) {
  FT_Face face = sized(index, size);
  if (!face) return 0;
  int width = 0;
  for (const unsigned char *at = (const unsigned char *) text; *at;) {
    if (!FT_Load_Char(face, next_codepoint(&at), FT_LOAD_TARGET_LIGHT)) width += (int) (face->glyph->advance.x >> 6);
  }
  return width;
}

void gc_text(int left, int top, int index, int size, const char *text, uint32_t color, int alpha) {
  FT_Face face = sized(index, size);
  if (!face) return;
  int baseline = top + (int) (face->size->metrics.ascender >> 6);
  for (const unsigned char *at = (const unsigned char *) text; *at;) {
    if (FT_Load_Char(face, next_codepoint(&at), FT_LOAD_RENDER | FT_LOAD_TARGET_LIGHT)) continue;
    FT_GlyphSlot glyph = face->glyph;
    int start_x = left + glyph->bitmap_left;
    int start_y = baseline - glyph->bitmap_top;
    if (glyph->bitmap.pixel_mode == FT_PIXEL_MODE_GRAY && glyph->bitmap.pitch >= 0) {
      int x0, y0, x1, y1;
      bounds(start_x, start_y, (int) glyph->bitmap.width, (int) glyph->bitmap.rows, &x0, &y0, &x1, &y1);
      for (int row = y0; row < y1; ++row) {
        const unsigned char *coverage = glyph->bitmap.buffer + (row - start_y) * glyph->bitmap.pitch;
        for (int col = x0; col < x1; ++col)
          mix(pixel(col, row), color, (coverage[col - start_x] * (unsigned) alpha + 127u) / 255u);
      }
    }
    left += (int) (glyph->advance.x >> 6);
    if (left >= canvas_width) break;
  }
}

/* Turn the landscape canvas onto the portrait buffer, a tile at a time to stay in cache. */
static void rotate_into(struct target *target) {
  for (int tile_y = 0; tile_y < (int) panel_height; tile_y += TILE) {
    int end_y = tile_y + TILE < (int) panel_height ? tile_y + TILE : (int) panel_height;
    for (int tile_x = 0; tile_x < (int) panel_width; tile_x += TILE) {
      int end_x = tile_x + TILE < (int) panel_width ? tile_x + TILE : (int) panel_width;
      for (int row = tile_y; row < end_y; ++row) {
        uint32_t *panel = (uint32_t *) (target->pixels + (size_t) row * target->dumb.pitch);
        for (int col = tile_x; col < end_x; ++col) {
          int left, top;
          from_panel(col, row, &left, &top);
          panel[col] = *pixel(left, top);
        }
      }
    }
  }
}

/*
 * Each frame is flipped in: command-mode panels only refresh on a commit.
 * Closing another client's DRM file can turn the CRTC off, so fall back to setting it again.
 */
void gc_present(void) {
  int next = (shown + 1) % BUFFERS;
  rotate_into(&targets[next]);
  shown = next;
  if (card < 0) return;
  uint32_t framebuffer = targets[next].framebuffer;
  if (drmModePageFlip(card, crtc, framebuffer, 0, NULL) != 0)
    drmModeSetCrtc(card, crtc, framebuffer, 0, 0, &connector, 1, &mode);
  drmVBlank vblank = {0};
  unsigned type = DRM_VBLANK_RELATIVE;
  if (pipe_index == 1) type |= DRM_VBLANK_SECONDARY;
  else if (pipe_index > 1) type |= ((unsigned) pipe_index << DRM_VBLANK_HIGH_CRTC_SHIFT) & DRM_VBLANK_HIGH_CRTC_MASK;
  vblank.request.type = (drmVBlankSeqType) type;
  vblank.request.sequence = 1;
  drmWaitVBlank(card, &vblank);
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
      int panel_x = (int) ((int64_t) (x - x_axis.minimum) * ((int) panel_width - 1) / (x_axis.maximum - x_axis.minimum));
      int panel_y = (int) ((int64_t) (y - y_axis.minimum) * ((int) panel_height - 1) / (y_axis.maximum - y_axis.minimum));
      from_panel(panel_x, panel_y, left, top);
      int state = touching ? (last_touching ? 2 : 1) : 3;
      last_touching = touching;
      return state;
    }
  }
  return 0;
}
