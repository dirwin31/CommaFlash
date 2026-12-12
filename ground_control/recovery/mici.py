"""comma four screens at 536x240, following openpilot's mici setup, reset, updater, dialogs and keyboard."""

from ground_control.recovery.look import MODELS, WHITE, View

GREY = 0xAAAAAA
TOP, TALL = 30, 180
PAD, SPACING = 20, 20
CARD, BIG, CIRCLE = 476, 402, 180
KEYBOARD_TOP = 70
SPACE, CAPS, NUMBERS, SYMBOLS, LETTERS = " ", "caps", "123", "#+=", "abc"
KEY_LAYOUTS = {
    "lower": (tuple("qwertyuiop"), (*"asdfghjkl", SPACE), (CAPS, *"zxcvbnm", NUMBERS)),
    "upper": (tuple("QWERTYUIOP"), (*"ASDFGHJKL", SPACE), (CAPS, *"ZXCVBNM", NUMBERS)),
    "numbers": (tuple("1234567890"), (*'-/:;()$&@"', SPACE), (SYMBOLS, *"~.,?!'#%", LETTERS)),
    "specials": (tuple("1234567890"), (*"`[]{}^*+=_", SPACE), (NUMBERS, *"\\|<>", LETTERS)),
}
ROW_PADDING = (44, 33, 44)


def interpolate(value, from_range, to_range):
    (low, high), (first, last) = from_range, to_range
    share = max(0.0, min(1.0, (value - low) / (high - low)))
    return first + (last - first) * share


class MiciView(View):
    font_scale = 1.16
    slide_direction = -1  # openpilot's mici sliders confirm right to left.

    # Navigation

    def back_action(self):
        screen = self.screen
        leave = screen.stop if screen.can_exit else None
        if screen.stage == "networks":
            return leave
        if screen.stage == "password":
            return lambda: screen.show_networks(screen.networks)
        if screen.stage == "channel":
            return leave or screen.scan
        if screen.stage == "review" and not screen.offline:
            return lambda: screen.joined(None)
        if screen.stage == "confirm":
            return lambda: screen.show("review")
        if screen.stage == "error":
            retry = self.error_retry()
            return retry[1] if retry else leave
        return None

    def can_swipe_back(self, start):
        return self.screen.stage != "password" or start[1] < self.height * 0.2

    def draw(self):
        super().draw()
        if self.back_action() is not None:
            self.display.round((self.width - 205) // 2, 6, 205, 8, 4, WHITE, 200)

    # openpilot widgets

    def scroller(self, items):
        """A horizontal row of (width, draw) cards that scrolls under the finger."""
        screen = self.screen
        content = 2 * PAD + sum(width for width, _ in items) + SPACING * (len(items) - 1)
        screen.scroll_axis = "x"
        screen.scroll_max = max(0, content - self.width)
        screen.scroll = min(screen.scroll, screen.scroll_max)
        x = PAD if screen.scroll_max else (self.width - content) // 2 + PAD
        for width, draw in items:
            screen.items.append((x, width))
            left = x - round(screen.scroll)
            if left < self.width and left + width > 0:
                draw(left)
            x += width + SPACING

    def card_stops(self):
        # The two small action buttons at the end share the last page.
        screen = self.screen
        return sorted({min(x - PAD, screen.scroll_max) for x, _ in screen.items})

    def card(self, title="", value="", icon=None):
        """GreyBigButton: information that cannot be tapped."""
        def draw(x):
            self.display.round(x, TOP, CARD, TALL, 36, WHITE, 38)
            width = CARD - 60
            icon_width = 0
            if icon:
                icon_width = self.display.image_size(icon)[0]
                self.display.image(icon, x + CARD - 30 - icon_width, TOP + 30, 230)
            if title:
                padding = 23
                used = self.label(title, x + 30, TOP + padding, width - (icon_width if value else 0),
                                  TALL - 2 * padding, 36, "bold", line_height=1.0)
                if value:
                    self.label(value, x + 30, TOP + padding + used + 4, width, TALL - 2 * padding - used - 4, 36,
                               valign="bottom", line_height=0.95)
            else:
                self.label(value, x + 30, TOP + 18, width, TALL - 36, 36, valign="middle", line_height=0.95)
        return CARD, draw

    def cards(self, text, title="", icon=None, lines=3):
        """Split a sentence across as many cards as it needs, so none of it is cut off."""
        rows = self.wrap(text, 36, "regular", CARD - 60)
        first = lines - 1 if title else lines
        groups = [rows[:first]] + [rows[index:index + lines] for index in range(first, len(rows), lines)]
        return [self.card(title if index == 0 else "", "\n".join(group), icon if index == 0 else None)
                for index, group in enumerate(groups)]

    def texture_button(self, x, y, width, height, name, action):
        pressed = self.screen.pressed(self.box(x, y, width, height))
        self.display.image(f"{name}_pressed" if pressed else name, x, y)
        self.hit(x, y, width, height, action)

    def big(self, title, value, action, icon=None):
        """BigButton: a tappable card."""
        def draw(x):
            self.texture_button(x, TOP, BIG, TALL, "button", action)
            inset = 98 if icon else 40
            if icon:
                self.display.image(icon, x + 30, TOP + 30)
            width = BIG - inset - 30
            size = 48 if len(title) <= 18 else 42
            if "\n" not in title and self.measure(title, size, "bold") > width:
                size = 36  # Two lines of a long network name.
            self.label(title, x + inset, TOP + 23, width, TALL - 46 - (48 if value else 0), size, "bold",
                       valign="top" if value else "bottom", line_height=0.9)
            if value:
                self.label(value, x + 40, TOP + TALL - 23 - self.pixels(36), BIG - 80, self.pixels(36), 36,
                           color=GREY, alpha=255)
        return BIG, draw

    def pill(self, text, action, green=False):
        def draw(x):
            self.texture_button(x, TOP, BIG, TALL, "start_button" if green else "continue", action)
            self.label(text, x + 30, TOP, BIG - 60, TALL, 48, "bold", align="center", valign="middle",
                       line_height=0.9)
        return BIG, draw

    def circle(self, icon, action, red=False):
        def draw(x):
            self.texture_button(x, TOP, CIRCLE, CIRCLE, "circle_red" if red else "circle", action)
            width, height = self.display.image_size(icon)
            self.display.image(icon, x + (CIRCLE - width) // 2, TOP + (CIRCLE - height) // 2, 230)
        return CIRCLE, draw

    # Pages

    def draw_startup(self):
        self.scroller([self.card("ground control", "", "green_info")])

    def draw_networks(self):
        screen = self.screen
        items = [self.card("connect to wi-fi", "swipe down\nto exit" if screen.can_exit else "", "green_info")]
        for network in screen.networks:
            if network.security == "Saved":
                icon, value = "wifi_full", "connected"
            else:
                level = "full" if network.signal >= -60 else "medium" if network.signal >= -72 else "low"
                icon, value = f"wifi_{level}", "open" if network.security == "Open" else "secured"
            items.append(self.big(network.name, value, lambda selected=network: screen.choose(selected), icon))
        if not screen.networks:
            items.append(self.card("", "No supported\nnetworks found"))
        items.append(self.pill("scan again", screen.scan))
        self.scroller(items)

    def draw_channel(self):
        screen = self.screen
        items = [
            self.card("ground control", "pick a StarPilot\nrelease", "green_info"),
            self.big("stable", "recommended", lambda: screen.channel("stable")),
            self.big("testing", "newest changes", lambda: screen.channel("testing")),
        ]
        if not screen.can_exit:
            items.append(self.big("change\nwi-fi", "", screen.scan))
        self.scroller(items)

    def draw_review(self):
        screen = self.screen
        release, plan = screen.selected, screen.plan
        details = f"{MODELS.get(release.model, release.model)}\nAGNOS {release.agnos_version}"
        revision = f"revision {release.revision[:10]}"
        if plan is None:
            items = [self.card("can't install", "" if screen.offline else "swipe down\nto go back", "red_warning")]
            items += self.cards(screen.unavailable)
            items.append(self.pill("check again", screen.begin if screen.offline
                                   else lambda: screen.channel(release.channel)))
            self.scroller(items)
            return
        revision += f"\nslot {plan.original.upper()} to {plan.target.upper()}"
        if screen.offline:
            items = [self.card("resume install", "uses the saved\nWi-Fi profile", "green_info")]
        else:
            items = [
                self.card(f"install {release.channel}", details, "green_info"),
                self.card("this erases", "software, settings\nand recordings", "warning"),
                self.card("", "accounts, SSH keys\nand other saved\nWi-Fi networks"),
            ]
        if self.erase_notes():
            items += self.cards(self.erase_notes())
        if not screen.offline:
            items.append(self.card("keeps wi-fi", screen.network.name))
        items.append(self.card("", revision if not screen.offline else f"{details}\n{revision.splitlines()[0]}"))
        if not screen.offline:
            items.append(self.circle("cancel", lambda: screen.joined(None)))
        items.append(self.circle("uninstall", lambda: screen.show("confirm"), red=True))
        self.scroller(items)

    def draw_confirm(self):
        """openpilot's BigConfirmationDialog with the red slider."""
        screen = self.screen
        left, width, knob = 8, 520, CIRCLE
        screen.track, screen.handle = self.box(left, TOP, width, TALL), knob
        offset = round(screen.slider.offset)
        self.display.image("slider_bg", left, TOP)
        fade = round(255 * (1 - offset / (width - knob)))
        text = {"resume": "slide to\nresume", "erase and install": "slide to\nerase &\ninstall",
                "reformat and install": "slide to\nreformat &\ninstall"}[self.slide_verb()]
        self.label(text, 20, TOP, self.width - knob - 50, TALL, 48, "bold", alpha=fade, align="right",
                   valign="middle", line_height=0.875)
        x = left + width - knob - offset
        self.display.image("circle_red_pressed" if screen.slider.start is not None else "circle_red", x, TOP)
        icon_width, icon_height = self.display.image_size("uninstall")
        self.display.image("uninstall", x + (knob - icon_width) // 2, TOP + (knob - icon_height) // 2)

    def draw_wait(self):
        screen = self.screen
        message, done, total = screen.transfer
        title = (message or screen.message).lower()
        width = self.width - 24
        size = next((size for size in (64, 48) if self.measure(title, size, "bold") <= width), 36)
        self.label(title, 12, 2, width, 80, size, "bold", line_height=0.9)
        if screen.installing:
            self.text("keep the comma plugged in", 12, 82, 28, color=GREY, alpha=255)
        if total > 0:
            done = max(0, min(done, total))
            line = self.pixels(132)
            self.text(f"{done * 100 // total}%", 12, self.height - line + 6, 132, alpha=150)
        else:
            step = int(screen.clock() / self.refresh) % 3
            for index in range(3):
                self.display.round(14 + index * 24, 190, 16, 16, 8, WHITE, 230 if index == step else 110)
        if screen.cancellation and screen.cancellation.available():
            x, y = self.width - 112, self.height - 112
            pressed = screen.pressed(self.box(x, y, 100, 100))
            self.display.image("small_button_pressed" if pressed else "small_button", x, y)
            self.display.image("cancel", x + 18, y + 18)
            self.hit(x, y, 100, 100, screen.cancellation.cancel)

    def draw_error(self):
        screen = self.screen
        retry = self.error_retry()
        hint = "swipe down\nto try again" if retry else ""
        items = [self.card("setup stopped", hint, "red_warning")]
        items += self.cards(screen.error)
        if screen.detail and screen.detail != screen.error:
            items += self.cards(screen.detail, "details")
        if retry:
            items.append(self.pill(retry[0].lower(), retry[1]))
        if screen.can_exit:
            items.append(self.pill("exit", screen.stop))
        if screen.abort:
            items.append(self.pill("cancel install", screen.cancel_install))
        self.scroller(items)

    def draw_reboot(self):
        self.scroller([
            self.card("install staged", "StarPilot checks\nits first boot", "green_info"),
            self.card("", "Keep the comma\nplugged in."),
            self.pill("reboot", self.screen.recovery.reboot, green=True),
        ])

    # Password entry: openpilot's BigInputDialog over its mici keyboard

    def keys(self):
        """Each key and where its center sits."""
        layout = KEY_LAYOUTS[self.screen.keys]
        left = (self.width - 520) // 2
        for row, (keys, padding) in enumerate(zip(layout, ROW_PADDING)):
            step = (520 - 2 * padding) / (len(keys) - 1)
            for index, key in enumerate(keys):
                yield key, left + padding + index * step, KEYBOARD_TOP + 33 + row * 52

    def closest_key(self, x, y):
        def distance(key_x, key_y):
            return abs(key_x - x) + abs(key_y + 10 - y)

        best = min(self.keys(), key=lambda entry: distance(*entry[1:]))
        current = self.screen.candidate
        if current is not None:
            held = next((entry for entry in self.keys() if entry[0] == current), None)
            if held and distance(*best[1:]) >= distance(*held[1:]) - 5:
                return current
        return best[0]

    def key_event(self, event, x, y):
        screen = self.screen
        if screen.stage != "password" or (event == 1 and y <= KEYBOARD_TOP):
            return False
        if event == 3:
            key, screen.candidate = screen.candidate, None
            if key is not None:
                self.commit(key)
        else:
            screen.candidate = self.closest_key(x, y) if y > KEYBOARD_TOP else None
        return True

    def commit(self, key):
        screen = self.screen
        if key == CAPS:
            screen.shift()
        elif key in (NUMBERS, SYMBOLS, LETTERS):
            screen.set_keys({NUMBERS: "numbers", SYMBOLS: "specials", LETTERS: "lower"}[key])
        else:
            screen.type_key(key)

    def password_swipe(self, x, y):
        # The green enter arrow points right. Keep downward swipes for going back.
        screen = self.screen
        start = screen.button_at(*screen.press)
        dx, dy = x - screen.press[0], y - screen.press[1]
        return (screen.password_ready and start is not None and start[1] == screen.connect
                and 0 <= y < KEYBOARD_TOP and dx > abs(dy)
                and (dx >= 60 or screen.button_at(x, y) == start))

    def draw_password(self):
        screen = self.screen
        candidate = screen.candidate if screen.candidate and len(screen.candidate) == 1 else ""
        shown = "•" * len(screen.password)
        field_left, field_width = 106, self.width - 212
        if not shown and not candidate:
            self.label("enter password...", field_left, 18, field_width + 100, self.pixels(35), 35, "medium", alpha=90)
        else:
            while shown and self.measure(shown + candidate, 35) > field_width:
                shown = shown[1:]
            self.text(shown, field_left, 18, 35, alpha=255)
            self.text(candidate, field_left + self.measure(shown, 35), 18, 35, alpha=128)
        if screen.password:
            self.display.rect(field_left + self.measure(shown, 35) + 3, 20, 4, 36, WHITE, 180)
            self.display.image("key_backspace", self.width - 69, 14)
            self.hit(self.width - field_left, 0, field_left, KEYBOARD_TOP, screen.backspace, repeat=True)
        ready = screen.password_ready
        self.display.image("key_enter" if ready else "key_enter_disabled", 10, 0)
        if ready:
            self.hit(0, 0, field_left, KEYBOARD_TOP, screen.connect)
        self.draw_keys()

    def draw_keys(self):
        screen = self.screen
        self.display.image("keyboard", (self.width - 520) // 2, KEYBOARD_TOP)
        keys = list(self.keys())
        selected = next((entry for entry in keys if entry[0] == screen.candidate), None)
        for key, x, y in keys:
            if selected and key == selected[0]:
                continue
            size, alpha = 42, 255
            if selected:
                dx, dy = x - selected[1], y - selected[2]
                distance = 0.941246 * max(abs(dx), abs(dy)) + 0.41 * min(abs(dx), abs(dy))
                push = interpolate(distance, (0, 250), (20, 0)) / (distance or 1)
                x, y = x + dx * push, y + dy * push
                size = round(interpolate(distance, (0, 150), (84, 42)))
                alpha = round(interpolate(distance, (0, 100), (255, 90)))
            self.draw_key(key, x, y, size, alpha)
        if selected:
            key, x, y = selected
            y = max(y - 120, 40)
            x += interpolate(x, (0, self.width), (100, -100))
            self.display.glow(round(x), round(y), 128, 0x000000, 225)
            self.draw_key(key, x, y, 128, 255)

    def draw_key(self, key, x, y, size, alpha):
        screen = self.screen
        icon = None
        if key == SPACE:
            icon = "key_space"
        elif key == CAPS:
            icon = "key_caps_lock" if screen.caps_lock else \
                "key_caps_upper" if screen.keys == "upper" else "key_caps_lower"
        if icon:
            width, height = self.display.image_size(icon)
            self.display.image(icon, round(x - width / 2), round(y - height / 2), alpha)
            return
        weight = "semibold"
        if len(key) > 1:
            weight, size = "bold", round(size * 24 / 42)
        self.text(key, x - self.measure(key, size, weight) / 2, y - self.pixels(size) / 2, size, weight, alpha=alpha)
