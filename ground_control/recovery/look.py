"""Drawing helpers shared by both screen families, mirroring openpilot's text layout."""

WHITE = 0xFFFFFF
MODELS = {"comma tici": "comma 3", "comma tizi": "comma 3X", "comma mici": "comma four"}


class View:
    font_scale = 1.0
    slide_direction = 1
    slop = 12
    back_distance = 80
    refresh = 0.4  # seconds between redraws while nothing is touched

    def __init__(self, screen):
        self.screen = screen

    @property
    def display(self):
        return self.screen.display

    @property
    def width(self):
        return self.display.width

    @property
    def height(self):
        return self.display.height

    # Text. size is the number openpilot passes to raylib, which scales it by FONT_SCALE.

    def pixels(self, size):
        return round(size * self.font_scale)

    def measure(self, text, size, weight="regular"):
        return self.display.measure(self.pixels(size), weight, text)

    def text(self, text, x, y, size, weight="regular", color=WHITE, alpha=230):
        x, y = round(x), round(y)
        if not text or alpha <= 0 or y >= self.height or y + self.pixels(size) <= 0:
            return
        if x >= self.width or x + self.measure(text, size, weight) <= 0:
            return
        self.display.text(x, y, self.pixels(size), weight, text, color, alpha)

    def elide(self, text, size, weight, width):
        if self.measure(text, size, weight) <= width:
            return text
        while text and self.measure(text + "...", size, weight) > width:
            text = text[:-1]
        return text.rstrip() + "..."

    def wrap(self, text, size, weight, width):
        lines = []
        for paragraph in text.split("\n"):
            line = ""
            for word in paragraph.split(" "):
                joined = f"{line} {word}" if line else word
                if self.measure(joined, size, weight) <= width:
                    line = joined
                    continue
                if line:
                    lines.append(line)
                while len(word) > 1 and self.measure(word, size, weight) > width:
                    cut = len(word) - 1
                    while cut > 1 and self.measure(word[:cut], size, weight) > width:
                        cut -= 1
                    lines.append(word[:cut])
                    word = word[cut:]
                line = word
            lines.append(line)
        return lines

    def label(self, text, x, y, width, height, size, weight="regular", color=WHITE, alpha=230,
              align="left", valign="top", line_height=1.0):
        """Wrap text into a box, ending in "..." only when it cannot fit. Returns the height used."""
        lines = self.wrap(text, size, weight, width)
        line = self.pixels(size)
        step = line * line_height * 0.9
        room = 1 + max(0, int((height - line) / step))
        if len(lines) > room:
            lines = lines[:room - 1] + [self.elide(lines[room - 1] + "...", size, weight, width)]
        total = line + step * (len(lines) - 1)
        if valign == "middle":
            y += (height - total) / 2
        elif valign == "bottom":
            y += height - total
        for index, row in enumerate(lines):
            offset = 0
            if align != "left":
                offset = width - self.measure(row, size, weight)
                if align == "center":
                    offset /= 2
            self.text(row, x + offset, y + step * index, size, weight, color, alpha)
        return total

    # Touch targets

    def box(self, x, y, width, height):
        return round(x), round(y), round(x + width), round(y + height)

    def hit(self, x, y, width, height, action, repeat=False, within=None):
        left, top, right, bottom = self.box(x, y, width, height)
        if within:
            left, top = max(left, within[0]), max(top, within[1])
            right, bottom = min(right, within[2]), min(bottom, within[3])
        box = max(left, 0), max(top, 0), min(right, self.width), min(bottom, self.height)
        if box[0] >= box[2] or box[1] >= box[3]:
            return
        self.screen.buttons.append((box, action))
        if repeat:
            self.screen.repeats.append(box)

    def key_event(self, event, x, y):
        return False

    def back_action(self):
        return None

    def can_swipe_back(self, start):
        return True

    def draw(self):
        getattr(self, f"draw_{self.screen.stage}", self.draw_startup)()

    # What the pages say, shared so both families make the same promises.

    def erase_notes(self):
        plan = self.screen.plan
        return {(True, True): "Reformats userdata and erases the recording drive.",
                (True, False): "Userdata will be reformatted.",
                (False, True): "Also erases the recording drive."}.get((plan.reformat, plan.media))

    def slide_verb(self):
        if self.screen.offline:
            return "resume"
        return "reformat and install" if self.screen.plan.reformat else "erase and install"

    def error_retry(self):
        """The error page's way forward, if it has one."""
        if self.screen.retry in (self.screen.home, self.screen.back_to_choices):
            return "Back", self.screen.retry
        if self.screen.retry is not None:
            return "Try again", self.screen.retry
        if self.screen.error.startswith("Wi-Fi could not start"):
            return None
        return "Scan Wi-Fi", self.screen.scan
