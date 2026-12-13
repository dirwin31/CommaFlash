"""Project Umbra recovery views for the 536 × 240 comma four display."""

from ground_control.recovery.look import MODELS, View

INK, MUTED, LOW = 0xF3F2F8, 0x9D9BB8, 0x120F20
PURPLE, CYAN, PINK = 0xC9AEFF, 0x4DE8E8, 0xFF9FAA

# Strokes relative to the center of each Umbra icon.
WEAK = (((-10, 5), (-5, 2), (0, 1), (5, 2), (10, 5)), ((-2, 11), (0, 10), (2, 11)))
ICONS = {
    "weak": WEAK,
    "wifi": (*WEAK, ((-15, -2), (-8, -6), (0, -7), (8, -6), (15, -2)),
             ((-20, -9), (-10, -14), (0, -16), (10, -14), (20, -9))),
    "shield": (((0, -20), (17, -13), (15, 4), (10, 12), (0, 20), (-10, 12), (-15, 4), (-17, -13), (0, -20)),
               ((-7, -1), (-2, 5), (8, -6))),
    "branch": (((-11, -13), (-11, 14)), ((-11, 7), (8, -2), (12, -9)),
               ((-15, -18), (-7, -18), (-7, -11), (-15, -11), (-15, -18)),
               ((8, -17), (16, -17), (16, -9), (8, -9), (8, -17)),
               ((-15, 13), (-7, 13), (-7, 20), (-15, 20), (-15, 13))),
    "chip": (((-14, -14), (14, -14), (14, 14), (-14, 14), (-14, -14)),
             *(((x, i * 14), (x, i * 20)) for x in (-7, 7) for i in (-1, 1)),
             *(((i * 14, y), (i * 20, y)) for y in (-7, 7) for i in (-1, 1))),
    "warning": (((0, -18), (20, 16), (-20, 16), (0, -18)), ((0, -5), (0, 3)), ((0, 9), (0, 10))),
    "download": (((0, -19), (0, 7)), ((-10, -3), (0, 7), (10, -3)), ((-17, 8), (-17, 17), (17, 17), (17, 8))),
    "key": (((-17, 0), (-17, -11), (-11, -17), (0, -17), (6, -11), (6, 0), (19, 13), (13, 19),
             (7, 13), (3, 14), (3, 9), (-1, 5), (-11, 5), (-17, 0)), ((-9, -9), (-7, -7))),
    "close": (((-12, -12), (12, 12)), ((-12, 12), (12, -12))),
    "back": (((18, 0), (-18, 0)), ((-6, -12), (-18, 0), (-6, 12))),
    "next": (((-18, 0), (18, 0)), ((6, -12), (18, 0), (6, 12))),
    "refresh": (((16, -6), (11, -13), (4, -17), (-5, -17), (-13, -12), (-17, -4), (-17, 4), (-12, 13),
                 (-4, 17), (5, 17), (12, 13), (16, 7)), ((16, -16), (16, -5), (5, -5))),
}


def pairs(cards):
    return [cards[i:i + 2] for i in range(0, len(cards), 2)]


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
    slide_direction = -1  # openpilot's mici sliders confirm right to left.

    # Navigation

    def back_action(self):
        screen = self.screen
        leave = screen.stop if screen.can_exit else None
        if screen.stage == "home":
            return leave
        if screen.stage in ("networks", "options"):
            return screen.home
        if screen.stage == "password":
            return screen.cancel_field
        if screen.stage == "source":
            return screen.source_back
        if screen.stage in ("summary", "channel"):
            return screen.back_to_choices
        if screen.stage == "review" and not screen.offline:
            return lambda: screen.show("channel")
        if screen.stage == "confirm":
            return lambda: screen.show("summary" if screen.direct_plan else "review")
        if screen.stage == "error":
            retry = self.error_retry()
            return retry[1] if retry else leave
        return None

    def can_swipe_back(self, start):
        return self.screen.stage != "password" or start[1] < self.height * 0.2

    def draw(self):
        super().draw()
        if self.back_action() is not None:
            self.display.round(233, 1, 70, 4, 2, MUTED)

    def icon(self, name, x, y, color):
        for stroke in ICONS[name]:
            for (ax, ay), (bx, by) in zip(stroke, stroke[1:]):
                self.display.line(x + ax, y + ay, x + bx, y + by, color)

    def surface(self, x, y, width, height, action, secondary):
        skin = "cyan" if secondary else "violet"
        self.display.image(f"umbra-{skin}-{width}x{height}", x, y)
        if action:
            if self.screen.pressed(self.box(x, y, width, height)):
                self.display.round(x, y, width, height, 12, PURPLE, 50)
            self.hit(x, y, width, height, action)

    def pages(self, pages, grid=False):
        """Keep one snap point per spread, even when several controls share a page."""
        screen = self.screen
        screen.scroll_axis = "x"
        screen.scroll_max = (len(pages) - 1) * self.width
        screen.scroll = min(screen.scroll, screen.scroll_max)
        for index, page in enumerate(pages):
            start = index * self.width
            screen.items.append((start, self.width))
            left = start - round(screen.scroll)
            if abs(left) >= self.width:
                continue
            for i, tile in enumerate(page):
                if grid is True or (grid and index in grid):
                    tile(left + 10 + (i % 2) * 262, 10 + (i // 2) * 110)
                else:
                    tile(left + (140 if len(page) == 1 else 8 + i * 264))
        if len(pages) > 1:
            pitch = min(23, (self.width - 20) / len(pages))
            start = (self.width - pitch * (len(pages) - 1)) / 2
            width = max(1, round(pitch * .74))
            for i in range(len(pages)):
                self.display.round(round(start + pitch * i - width / 2), 235, width, 2, 1, 0x636A76)
            active = start + pitch * screen.scroll / self.width
            self.display.round(round(active - width / 2), 234, width, 4, 2, 0xDDFFFF)

    def card_stops(self):
        return [x for x, _ in self.screen.items]

    def card(self, title, value, icon, action=None, *, secondary=False, danger=False):
        def draw(x):
            self.surface(x, 8, 256, 216, action, secondary)
            accent = PINK if danger else CYAN if secondary else PURPLE
            size = 28
            while size > 19 and len(self.wrap(title, size, "bold", 236)) > 2:
                size -= 1
            titles = self.wrap(title, size, "bold", 236) if title else []
            details = self.wrap(value, 21, "medium", 232) if value else []
            height = len(titles) * (size + 4) + len(details) * 25
            y = min(58, 211 - height - 56) if icon else 116 - height // 2
            if icon:
                self.icon(icon, x + 128, y + 20, accent)
                y += 56
            for rows, font, step, weight, color in ((titles, size, size + 4, "bold", INK),
                                                    (details, 21, 25, "medium", PINK if danger else CYAN)):
                for row in rows:
                    self.text(row, x + (256 - self.measure(row, font, weight)) / 2, y, font, weight, color, 255)
                    y += step
        return draw

    def paragraphs(self, text, title=""):
        lines = self.wrap(text, 21, "medium", 232)
        return [self.card(title if i == 0 else "", "\n".join(lines[i:i + 5]), None)
                for i in range(0, len(lines), 5)]

    def draw_startup(self):
        self.pages([[self.card("Ground Control", "Starting", "download")]])

    def draw_networks(self):
        screen = self.screen
        if len(screen.networks) == 1 and screen.networks[0].security == "Saved":
            network = screen.networks[0]
            self.pages([[self.card("Use Wi-Fi", self.elide_network(network.name), "wifi",
                                   lambda: screen.choose(network), secondary=True),
                         self.card("Scan again", "Refresh connection", "refresh", screen.scan)]])
            return

        def tile(title, value, action, icon, secondary=False):
            def draw(x, y):
                self.surface(x, y, 254, 102, action, secondary)
                self.icon(icon, x + 32, y + 43, CYAN if secondary else PURPLE)
                size = next((s for s in (23, 21, 19, 17, 15) if len(self.wrap(title, s, "bold", 183)) <= 2), 14)
                self.label(title, x + 60, y + 6, 183, 58, size, "bold", INK, 255, valign="middle", line_height=1.15)
                self.label(value, x + 60, y + 66, 183, 26, 17, "medium", CYAN if secondary else PURPLE, 255)
            return draw

        items = []
        for network in screen.networks:
            saved = network.security == "Saved"
            value = "Connected" if saved else "Open" if network.security == "Open" else "Secured"
            icon = "wifi" if saved or network.signal >= -67 else "weak"
            items.append(tile(network.name, value, lambda n=network: screen.choose(n), icon, saved))
        if not items:
            items.append(tile("No networks", "Check Wi-Fi", None, "wifi"))
        items.append(tile("Scan again", "Wi-Fi networks", screen.scan, "refresh"))
        self.pages([items[i:i + 4] for i in range(0, len(items), 4)], grid=True)

    def option_tile(self, title, value, action):
        def draw(x, y):
            configured = title in ("Pre-load SSH key", "Save Wi-Fi") and action and value != "Off"
            active = value == "On" or title in ("Review", "Repair AGNOS") or configured
            self.surface(x, y, 254, 102, action, active)
            self.label(title, x + 14, y + 10, 226, 42, 24, "bold", INK if action else MUTED, 255, valign="middle")
            danger = title == "Factory Reset" or (title == "Delete old data" and active)
            color = PINK if danger else CYAN if active else PURPLE
            self.label(value, x + 14, y + 55, 226, 33, 19, "medium", color, 255, valign="middle")
        return draw

    def draw_options(self):
        tiles = [self.option_tile(*item) for item in self.screen.option_items()]
        self.pages([tiles[i:i+4] for i in range(0, len(tiles), 4)], grid=True)

    def draw_home(self):
        items = self.screen.home_items()
        first = [self.option_tile(*item) for item in items[:4]]
        second = [self.card(title, value, icon, action, secondary=icon == "shield")
                  for (title, value, action), icon in zip(items[4:], ("shield", "back"))]
        self.pages([first, second], grid={0})

    draw_source = draw_options

    def draw_summary(self):
        screen = self.screen
        cards = []
        for title, text in screen.summary():
            cards.extend(self.paragraphs(text, title))
        self.pages([*pairs(cards), [self.card("Back", "Change options", "back", screen.back_to_choices),
                                    self.card("Continue", screen.direct_verb(), "next",
                                              lambda: screen.show("confirm"), secondary=True)]])

    def draw_channel(self):
        screen = self.screen
        pages = [[self.card("Stable", "Recommended", "shield", lambda: screen.channel("stable")),
                  self.card("Testing", "Latest changes", "branch", lambda: screen.channel("testing"), secondary=True)]]
        if not screen.can_exit:
            pages.append([self.card("Change Wi-Fi", "Choose a network", "wifi", screen.scan)])
        self.pages(pages)

    def draw_review(self):
        screen = self.screen
        release, plan = screen.selected, screen.plan
        details = f"{MODELS.get(release.model, release.model)}\nAGNOS {release.agnos_version}"
        revision = f"Revision {release.revision[:10]}"
        if plan is None:
            cards = [self.card("Can't install", "", "warning", danger=True), *self.paragraphs(screen.unavailable)]
            cards.append(self.card("Check again", "", "refresh", screen.begin if screen.offline
                                   else lambda: screen.channel(release.channel)))
            self.pages(pairs(cards))
            return
        if screen.offline:
            cards = [self.card("Resume install", "Uses saved Wi-Fi", "refresh")]
        else:
            cards = [self.card(f"Install {release.channel.title()}", details, "download"),
                     self.card("This erases", "Software, settings\nand recordings", "warning", danger=True),
                     self.card("Also erased", "Accounts, SSH keys\nand other saved\nWi-Fi networks", "key", danger=True),
                     self.card("Keep Wi-Fi", self.elide_network(screen.network.name), "wifi", secondary=True)]
        if self.erase_notes():
            cards.append(self.card("Storage", self.erase_notes(), "warning", danger=True))
        version = details if screen.offline else f"Slot {plan.original.upper()} to {plan.target.upper()}"
        cards.append(self.card("Target", f"{version}\n{revision}", "chip"))
        actions = []
        if not screen.offline:
            actions.append(self.card("Cancel", "Go back", "back", lambda: screen.show("channel")))
        actions.append(self.card("Continue", "Final confirmation", "next", lambda: screen.show("confirm"), secondary=True))
        self.pages([*pairs(cards), actions])

    def elide_network(self, name):
        rows = self.wrap(name, 21, "medium", 232)
        if len(rows) > 4:
            rows = rows[:3] + [self.elide(" ".join(rows[3:]), 21, "medium", 232)]
        return "\n".join(rows)

    def draw_confirm(self):
        screen = self.screen
        danger = not screen.offline
        color = PINK if danger else CYAN
        self.surface(10, 12, 516, 100, None, not danger)
        self.icon("warning" if danger else "refresh", 58, 62, color)
        title = screen.direct_verb() if screen.direct_plan else {"resume": "Resume installation", "erase and install": "Erase and install",
                 "reformat and install": "Reformat and install"}[self.slide_verb()]
        self.label(title, 101, 12, 415, 100, 34, "bold", INK, 255, valign="middle", line_height=1.15)
        screen.track, screen.handle = self.box(8, 131, 520, 101), 180
        offset = round(screen.slider.offset)
        self.display.round(8, 131, 520, 101, 16, LOW)
        self.text("Slide left to confirm", 31, 167, 24, "medium", MUTED, max(0, round(255 * (1 - offset / 170))))
        self.display.round(352 - offset, 136, 172, 91, 13, 0x642436 if danger else 0x24444E)
        self.icon("back", 438 - offset, 181, color)

    def draw_wait(self):
        screen = self.screen
        message, done, total = screen.transfer
        self.surface(10, 10, 516, 100, None, False)
        title = message or screen.message
        self.label(title, 28, 15, 480, 57, 26, "bold", INK, 255, valign="middle", line_height=1.1)
        if screen.installing:
            self.text("Keep the comma plugged in", 28, 76, 20, "medium", PURPLE, 255)
        cancel = screen.cancellation and screen.cancellation.available()
        width = 356 if cancel else 476
        self.display.round(30, 189, width, 12, 6, 0x413853)
        if total > 0:
            share = max(0, min(1, done / total))
            self.text(f"{int(share * 100)}%", 30, 128, 44, "bold", INK, 255)
            x, length = 30, round(width * share)
        else:
            phase = 1 - abs(screen.clock() % 2 - 1)
            x, length = 30 + round(width * .65 * phase), round(width * .35)
        if length >= 12:
            self.display.round(x, 189, 12, 12, 6, CYAN)
            self.display.round(x + length - 12, 189, 12, 12, 6, 0x9D72FF)
            for i in range(length - 12):
                t = i / (length - 12)
                color = (round(77 + 80 * t) << 16) | (round(232 - 118 * t) << 8) | round(232 + 23 * t)
                self.display.rect(x + 6 + i, 189, 1, 12, color)
        elif length:
            self.display.round(x, 189, length, 12, 6, CYAN)
        if cancel:
            self.display.round(416, 125, 100, 100, 14, 0x241E3E if screen.pressed(self.box(416, 125, 100, 100)) else LOW)
            self.icon("close", 466, 175, PURPLE)
            self.hit(416, 125, 100, 100, screen.cancellation.cancel)

    def draw_error(self):
        screen = self.screen
        retry = self.error_retry()
        cards = [self.card("Setup stopped", "", "warning", danger=True), *self.paragraphs(screen.error)]
        if screen.detail and screen.detail != screen.error:
            cards += self.paragraphs(screen.detail, "Details")
        if retry:
            cards.append(self.card(retry[0], "", "refresh", retry[1]))
        if screen.can_exit:
            cards.append(self.card("Exit", "", "back", screen.stop))
        if screen.abort:
            cards.append(self.card("Cancel install", "", "close", screen.cancel_install, danger=True))
        self.pages(pairs(cards))

    def draw_reboot(self):
        if self.screen.direct_plan:
            self.pages([[self.card("Complete", self.screen.direct_verb(), "chip"),
                         self.card("Reboot", "Restart device", "refresh", self.screen.recovery.reboot, secondary=True)]])
            return
        self.pages([[self.card("Install staged", "Keep the comma\nplugged in", "shield"),
                     self.card("Reboot", "Check first boot", "refresh", self.screen.recovery.reboot, secondary=True)]])

    # Keep the keyboard touch map and expanding key preview.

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
        # The enter arrow points right. Keep downward swipes for going back.
        screen = self.screen
        start = screen.button_at(*screen.press)
        dx, dy = x - screen.press[0], y - screen.press[1]
        return (screen.password_ready and start is not None and start[1] == screen.connect
                and 0 <= y < KEYBOARD_TOP and dx > abs(dy)
                and (dx >= 60 or screen.button_at(x, y) == start))

    def draw_password(self):
        screen = self.screen
        ready = screen.password_ready
        self.display.round(8, 7, 67, 58, 12, 0x254D4D if ready else 0x1A152E)
        self.icon("next", 41, 36, CYAN if ready else MUTED)
        if ready:
            self.hit(0, 0, 80, KEYBOARD_TOP, screen.connect)
        self.display.round(84, 7, 371, 58, 10, LOW)
        self.display.round(464, 7, 64, 58, 12, LOW)
        self.display.image("key_backspace", 475, 18, 255 if screen.password else 110)
        if screen.password:
            self.hit(460, 0, 76, KEYBOARD_TOP, screen.backspace, repeat=True)
        candidate = "•" if screen.candidate and len(screen.candidate) == 1 else ""
        if screen.reveal and candidate:
            candidate = screen.candidate
        shown = screen.password if screen.reveal else "•" * len(screen.password)
        occupied = bool(shown or candidate)
        self.text(self.elide(screen.prompt, 17 if occupied else 24, "bold", 350), 94, 10 if occupied else 21, 17 if occupied else 24, "bold", PURPLE, 255)
        if occupied:
            while shown and self.measure(shown + candidate, 27) > 344:
                shown = shown[1:]
            self.text(shown, 94, 30, 27, color=INK, alpha=255)
            self.text(candidate, 94 + self.measure(shown, 27), 30, 27, color=MUTED, alpha=255)
            self.display.rect(96 + self.measure(shown + candidate, 27), 34, 2, 22, CYAN)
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
        self.text(key, x - self.measure(key, size, weight) / 2, y - self.pixels(size) / 2, size, weight, color=INK, alpha=alpha)
