"""comma 3 and 3X screens at 2160x1080, following openpilot's tici setup, updater and keyboard."""

from ground_control.recovery.look import MODELS, View

TEXT = 0xE4E4E4
GREY = 0x9A9A9A
RED_TEXT = 0xFF594F
PANEL = 0x333333
STYLES = {  # background, pressed
    "normal": (0x333333, 0x4A4A4A),
    "primary": (0x465BEA, 0x3049F4),
    "danger": (0xE22C2C, 0xFF2424),
    "key": (0x444444, 0x333333),
}
MARGIN = 50
BUTTON_HEIGHT = 160
SPACING = 50
ROW_HEIGHT = 160
KNOB = 300
KEY_LAYOUTS = {
    "lower": ("qwertyuiop", "asdfghjkl", ("shift", *"zxcvbnm", "backspace"), ("123", "/", "-", "space", ".", "enter")),
    "upper": ("QWERTYUIOP", "ASDFGHJKL", ("shift", *"ZXCVBNM", "backspace"), ("123", "/", "-", "space", ".", "enter")),
    "numbers": ("1234567890", ("-", "/", ":", ";", "(", ")", "$", "&", "@", '"'),
                ("#+=", "_", ",", "?", "!", "`", "backspace"), ("abc", "space", ".", "enter")),
    "specials": (("[", "]", "{", "}", "#", "%", "^", "*", "+", "="), ("_", "\\", "|", "~", "<", ">"),
                 ("123", "-", ",", "?", "!", "'", "backspace"), ("abc", "space", ".", "enter")),
}


class BigView(View):
    font_scale = 1.242
    slop = 30

    def can_swipe_back(self, start):
        return False  # The big UI has buttons for this.

    def button(self, x, y, width, height, text, action, style="normal", size=60, enabled=True):
        pressed = enabled and self.screen.pressed(self.box(x, y, width, height))
        background = STYLES[style][1 if pressed else 0] if enabled else PANEL
        self.display.round(round(x), round(y), round(width), round(height), 10, background)
        if text:
            self.label(text, x + 20, y, width - 40, height, size, "medium", TEXT, 255 if enabled else 51,
                       align="center", valign="middle")
        if enabled and action:
            self.hit(x, y, width, height, action)

    def icon(self, name, x, y, width, height, alpha=255):
        art_width, art_height = self.display.image_size(name)
        self.display.image(name, round(x + (width - art_width) / 2), round(y + (height - art_height) / 2), alpha)

    def title(self, text, y=MARGIN, width=None):
        self.label(text, MARGIN + 20, y, width or self.width - 2 * MARGIN - 20, 112, 90, "bold", TEXT, 255)

    def bottom(self, left=None, right=None, style="primary"):
        """openpilot's pair of bottom buttons. Either side may be absent."""
        top = self.height - MARGIN - BUTTON_HEIGHT
        half = (self.width - 2 * MARGIN - SPACING) / 2
        if left:
            self.button(MARGIN, top, half, BUTTON_HEIGHT, *left)
        if right:
            self.button(MARGIN + half + SPACING, top, half, BUTTON_HEIGHT, *right, style=style)

    def draw_startup(self):
        self.title("Ground Control", 280)

    def draw_networks(self):
        screen = self.screen
        self.title("Connect to Wi-Fi")
        top, height = 190, self.height - 190 - BUTTON_HEIGHT - 2 * MARGIN
        self.display.round(MARGIN, top, self.width - 2 * MARGIN, height, 20, PANEL)
        panel = (MARGIN, top, self.width - MARGIN, top + height)
        left, right = 2 * MARGIN, self.width - 2 * MARGIN
        screen.scroll_axis = "y"
        screen.scroll_max = max(0, len(screen.networks) * ROW_HEIGHT - height)
        screen.scroll = min(screen.scroll, screen.scroll_max)
        self.display.clip(MARGIN, top, self.width - 2 * MARGIN, height)
        for index, network in enumerate(screen.networks):
            y = top + index * ROW_HEIGHT - round(screen.scroll)
            if y >= top + height or y + ROW_HEIGHT <= top:
                continue
            if screen.pressed(self.box(MARGIN, max(y, top), self.width - 2 * MARGIN, ROW_HEIGHT)):
                self.display.rect(left, y, right - left, ROW_HEIGHT, 0x4A4A4A)
            self.label(network.name, left + 20, y, right - left - 480, ROW_HEIGHT, 55,
                       color=TEXT, alpha=255, valign="middle")
            self.network_status(network, right, y)
            if index < len(screen.networks) - 1:
                self.display.rect(left, y + ROW_HEIGHT - 2, right - left, 2, 0x5A5A5A)
            self.hit(MARGIN, y, self.width - 2 * MARGIN, ROW_HEIGHT,
                     lambda selected=network: screen.choose(selected), within=panel)
        self.display.clip()
        if not screen.networks:
            self.label("No supported networks found", left, top, right - left, height, 60, color=GREY, alpha=255,
                       align="center", valign="middle")
        self.bottom(("Back", screen.home), ("Scan again", screen.scan))

    def network_status(self, network, right, y):
        if network.security == "Saved":
            self.label("Connected", right - 420, y, 400, ROW_HEIGHT, 48, color=GREY, alpha=255,
                       align="right", valign="middle")
            return
        strength = "full" if network.signal >= -55 else "high" if network.signal >= -65 else \
            "medium" if network.signal >= -75 else "low"
        self.icon(f"big_wifi_{strength}", right - 80, y, 50, ROW_HEIGHT)
        if network.security != "Open":
            self.icon("big_lock", right - 180, y, 50, ROW_HEIGHT)

    def draw_password(self):
        screen = self.screen
        left, top, width = MARGIN, MARGIN, self.width - 2 * MARGIN
        self.title(screen.prompt if screen.field else "Enter password", top, width - 420)
        self.label("Recovery options" if screen.field else f'for "{screen.network.name}"', left + 20, top + 105, width - 420, 70, 55, color=GREY, alpha=255)
        self.button(left + width - 386, top, 386, 125, "Cancel", screen.cancel_field)

        entry = top + 180
        shown = screen.password if screen.reveal else "•" * len(screen.password)
        while shown and self.measure(shown, 80) > width - 240:
            shown = shown[1:]
        self.text(shown, left + 45, entry, 80, color=TEXT, alpha=255)
        self.display.rect(left + 25, entry + 105, width - 25, 3, 0xBDBDBD)
        eye = left + width - 140
        self.icon("big_eye" if screen.reveal else "big_eye_closed", eye, entry - 10, 140, 100)
        self.hit(eye, entry - 10, 140, 100, screen.toggle_reveal)
        self.keyboard(left, top + 300, width, self.height - 2 * MARGIN - 300)

    def keyboard(self, left, top, width, height):
        layout = KEY_LAYOUTS[self.screen.keys]
        gap = 15
        key_height = (height - 3 * gap) / 4
        widest = (width - (len(layout[2]) - 1) * gap) / len(layout[2])
        for row, keys in enumerate(layout):
            inset = 90 if row == 1 else 0
            key_width = min((width - 2 * inset - gap * (len(keys) - 1)) / len(keys), widest)
            x = left + inset
            y = top + row * (key_height + gap)
            for key in keys:
                span = {"space": key_width * 3 + gap * 2, "enter": key_width * 2 + gap}.get(key, key_width)
                self.key(key, x, y, span, key_height)
                x += span + gap

    def key(self, key, x, y, width, height):
        screen = self.screen
        if key == "enter":
            ready = screen.password_ready
            self.button(x, y, width, height, "", screen.connect, "primary", enabled=ready)
            self.icon("big_arrow", x, y, width, height, 255 if ready else 51)
            return
        actions = {
            "shift": screen.shift, "backspace": screen.backspace, "space": lambda: screen.type_key(" "),
            "123": lambda: screen.set_keys("numbers"), "#+=": lambda: screen.set_keys("specials"),
            "abc": lambda: screen.set_keys("lower"),
        }
        action = actions.get(key, lambda value=key: screen.type_key(value))
        label = {"shift": "", "backspace": "", "space": "", "abc": "ABC"}.get(key, key)
        pressed = screen.pressed(self.box(x, y, width, height))
        self.display.round(round(x), round(y), round(width), round(height), 10, STYLES["key"][1 if pressed else 0])
        if label:
            self.label(label, x, y, width, height, 85, "medium", 0xDDDDDD, 255, align="center", valign="middle")
        if key == "shift":
            icon = "big_caps" if screen.caps_lock else "big_shift_fill" if screen.keys == "upper" else "big_shift"
            self.icon(icon, x, y, width, height)
        elif key == "backspace":
            self.icon("big_backspace", x, y, width, height)
        self.hit(x, y, width, height, action, repeat=key == "backspace")

    def draw_options(self):
        screen = self.screen
        source = screen.stage == "source"
        title = "Ground Control" if screen.stage == "home" else "Recovery options"
        if screen.stage == "home" and screen.reason == "preview":
            title += " preview"
        self.title("Software source" if source else title)
        width = (self.width - 3 * MARGIN) / 2
        items = screen.option_items()
        pitch = {4: 299, 6: 268}.get(len(items), 166)
        for i, (title, value, action) in enumerate(items):
            danger = title == "Factory Reset" or (title == "Delete old data" and value == "On")
            style = "danger" if danger else (
                "primary" if value == "On" or title in ("Review", "Repair AGNOS", "Signed install") else "normal")
            self.button(MARGIN + (i % 2) * (width + MARGIN), 185 + pitch * (i // 2), width, pitch - 18,
                        title + "   " + self.elide(value, 43, "medium", 430), action, style, 43, bool(action))
        if screen.stage == "options":
            self.bottom(("Main menu", screen.home))

    draw_home = draw_options
    draw_source = draw_options

    def draw_summary(self):
        screen = self.screen
        self.title("Review recovery")
        pages = [[]]
        top = self.height - MARGIN - BUTTON_HEIGHT
        space = top - 190
        used = 0
        for title, value in screen.summary():
            lines = self.wrap(value, 36, "medium", self.width - 600)
            height = 56 * len(lines)
            if used + height > space:
                pages.append([])
                used = 0
            pages[-1].append((title, value, height))
            used += height
        page = screen.summary_page
        y = 175
        for title, value, height in pages[page]:
            color = RED_TEXT if title in ("Delete old data", "Trust required", "Grant SSH access") else TEXT
            self.label(title, 70, y, 440, 55, 38, "bold", color, 255)
            self.label(value, 530, y, self.width - 600, height, 36, "medium", TEXT, 255, line_height=1.15)
            y += height

        def change(delta):
            screen.summary_page += delta
            screen.show("summary")

        back = ("Back", (lambda: change(-1)) if page else screen.back_to_choices)
        if page + 1 < len(pages):
            self.bottom(back, ("Next", lambda: change(1)))
            return
        self.button(MARGIN, top, 460, BUTTON_HEIGHT, *back)
        self.slider(560, top, self.width - MARGIN - 560, BUTTON_HEIGHT, "Slide to " + screen.direct_verb().lower())

    def draw_channel(self):
        screen = self.screen
        self.title("Choose Software to Use")
        for index, (name, label, note) in enumerate((("stable", "StarPilot Stable", "Recommended"),
                                                     ("testing", "StarPilot Testing", "Newest changes"))):
            y = 212 + index * 260
            selected = screen.choice == name
            self.button(MARGIN, y, self.width - 2 * MARGIN, 230, "", lambda value=name: self.select(value),
                        "primary" if selected else "normal")
            self.label(label, MARGIN + 80, y, 1200, 230, 80, "medium", TEXT, 255, valign="middle")
            self.label(note, self.width - MARGIN - 800, y, 560, 230, 52, color=TEXT, alpha=150,
                       align="right", valign="middle")
            if selected:
                self.icon("big_check", self.width - MARGIN - 195, y, 100, 230)
        self.bottom(("Back", screen.back_to_choices), ("Continue", lambda: screen.channel(screen.choice)))

    def select(self, name):
        self.screen.choice = name

    def draw_review(self):
        screen = self.screen
        release, plan = screen.selected, screen.plan
        self.title(f"Install StarPilot {release.channel.title()}")
        facts = [MODELS.get(release.model, release.model), f"AGNOS {release.agnos_version}",
                 f"revision {release.revision[:12]}"]
        if plan is not None:
            facts.append(f"slot {plan.original.upper()} to {plan.target.upper()}")
        left, width = MARGIN + 20, self.width - 2 * MARGIN - 40
        self.label("  ·  ".join(facts), left, 175, width, 70, 50, color=GREY, alpha=255)
        if plan is None:
            self.display.image("big_warning", left, 300)
            self.label("Cannot install yet", left + 190, 300, width - 190, 140, 80, "bold", RED_TEXT, 255,
                       valign="middle")
            self.label(screen.unavailable, left, 480, width, 360, 68, color=TEXT, alpha=255)
        elif screen.offline:
            self.label("Resume the saved installation with its saved Wi-Fi profile.", left, 300, width, 200, 68,
                       color=TEXT, alpha=255)
            if self.erase_notes():
                self.label(self.erase_notes(), left, 520, width, 200, 68, color=RED_TEXT, alpha=255)
        else:
            self.label("This erases everything on the device:", left, 280, width, 90, 68, "bold", RED_TEXT, 255)
            for index, item in enumerate(("Software, settings and recordings",
                                          "Accounts, SSH keys and other saved Wi-Fi networks")):
                self.text("•", left + 10, 385 + index * 100, 68, color=TEXT, alpha=255)
                self.label(item, left + 70, 385 + index * 100, width - 70, 90, 68, color=TEXT, alpha=255)
            if self.erase_notes():
                self.label(self.erase_notes(), left, 600, width, 90, 60, "medium", RED_TEXT, 255)
            self.label("Keeps Wi-Fi: " + screen.network.name, left, 720, width, 80, 55, color=GREY, alpha=255)

        top = self.height - MARGIN - BUTTON_HEIGHT
        back = ("Back", lambda: screen.show("channel")) if not screen.offline else None
        if plan is None:
            check = ("Check again", screen.begin if screen.offline else lambda: screen.channel(release.channel))
            self.bottom(back, check)
            return
        start = MARGIN
        if back:
            self.button(MARGIN, top, 460, BUTTON_HEIGHT, *back)
            start += 460 + SPACING
        self.slider(start, top, self.width - MARGIN - start, BUTTON_HEIGHT, f"Slide to {self.slide_verb()}")

    def slider(self, x, y, width, height, text):
        screen = self.screen
        screen.track, screen.handle = self.box(x, y, width, height), KNOB
        offset = screen.slider.offset
        self.display.round(x, y, width, height, 10, PANEL)
        fade = 255 - round(255 * offset / (width - KNOB))
        self.label(text, x + KNOB, y, width - KNOB - 20, height, 60, "medium", TEXT, fade,
                   align="center", valign="middle")
        knob = x + round(offset)
        self.display.round(knob, y, KNOB, height, 10, STYLES["danger"][1 if screen.slider.start is not None else 0])
        self.icon("big_arrow", knob, y, KNOB, height)

    def draw_wait(self):
        screen = self.screen
        message, done, total = screen.transfer
        left, width = 150, self.width - 300
        self.label(message or screen.message, left, 300, width, 140, 90, "semibold", TEXT, 255)
        if total > 0:
            done = max(0, min(done, total))
            self.display.round(left, 500, width, 48, 24, 0x292929)
            if done:
                self.display.round(left, 500, max(48, width * done // total), 48, 24, 0x364DEF)
            self.label(f"{done * 100 // total}%", left, 590, width, 80, 60, color=GREY, alpha=255)
        else:
            step = int(screen.clock() / self.refresh) % 3
            for index in range(3):
                self.display.round(left + index * 60, 500, 32, 32, 16, TEXT, 230 if index == step else 80)
        if screen.installing:
            self.label("Keep the comma plugged in.", left, 710, width, 80, 60, color=TEXT, alpha=255)
        if screen.cancellation and screen.cancellation.available():
            self.button(MARGIN, self.height - MARGIN - BUTTON_HEIGHT, 500, BUTTON_HEIGHT, "Cancel",
                        screen.cancellation.cancel)

    def draw_error(self):
        screen = self.screen
        left, width = 117, self.width - 234
        self.display.image("big_warning", left, 80)
        self.label("Something Went Wrong", left, 260, width, 115, 90, "bold", TEXT, 255)
        self.label(screen.error, left, 400, width, 220, 80, color=TEXT, alpha=255)
        if screen.detail and screen.detail != screen.error:
            self.label(screen.detail, left, 650, width, 160, 48, color=GREY, alpha=255)
        leave = ("Exit", screen.stop) if screen.can_exit else None
        if screen.abort:
            leave = ("Cancel install", screen.cancel_install)
        self.bottom(leave, self.error_retry())

    def draw_reboot(self):
        if self.screen.direct_plan:
            self.title("Recovery complete")
            self.bottom(None, ("Reboot", self.screen.recovery.reboot))
            return
        self.label("Installation staged", 165, 260, self.width - 330, 115, 90, "bold", TEXT, 255)
        self.label("StarPilot checks its first boot after restart. Keep the comma plugged in.", 165, 400,
                   self.width - 500, 300, 80, color=TEXT, alpha=255)
        self.button(MARGIN, self.height - MARGIN - BUTTON_HEIGHT, self.width - 2 * MARGIN, BUTTON_HEIGHT,
                    "Reboot into StarPilot", self.screen.recovery.reboot, "primary")
