# BOARD_ROLE: set "left" or "right" in settings.toml
# Soccer Ball Pass - Matrix Portal S3
# Adapted from Ghost Pass by Prof. John Gallaugher @gallaugher
#
# Interaction:
#   1-click  = KICK  (ball rolls off to the other screen)
#   2-clicks = CATCH (during catch window -> ball immediately returned)
#   Miss catch window -> ball idles at corner until kicked
#
# Files needed on LEFT board:
#   ball-idle.bmp, ball-kick.bmp, ball-enter-left.bmp, ball-corner-left.bmp
# Files needed on RIGHT board:
#   ball-idle.bmp, ball-kick-left.bmp, ball-enter-right.bmp, ball-corner-right.bmp
#
# Create a new Adafruit IO feed named: ball_position
# (separate from ghost_position if running both projects)

import time, board, displayio, os, ssl, socketpool, wifi, digitalio
from adafruit_matrixportal.matrix import Matrix
import adafruit_imageload
import adafruit_minimqtt.adafruit_minimqtt as MQTT

# -- Board identity -------------------------------------------------------------
BOARD_ROLE = os.getenv("BOARD_ROLE", "left")   # "left" or "right"
print(f"Starting as: {BOARD_ROLE} board")

# -- Tuning ---------------------------------------------------------------------
MATRIX_W, MATRIX_H  = 64, 32
IDLE_SPEED           = 0.12   # seconds per idle frame
WALK_SPEED           = 0.125  # seconds per kick/enter frame (24 frames * 0.125 = 3.0s)
CORNER_SPEED         = 0.15   # seconds per corner-idle frame
MQTT_INTERVAL        = 0.5    # how often to poll MQTT
BUTTON_LOCKOUT       = 0.15   # suppress bounce after a send
WIFI_RETRY_LIMIT     = 5

# Catch mechanic timing
CATCH_WINDOW         = 5.0    # seconds after ball arrives to attempt catch
DOUBLE_CLICK_WINDOW  = 1.2    # max seconds between click 1 and click 2

# -- Display --------------------------------------------------------------------
matrix = Matrix(width=MATRIX_W, height=MATRIX_H, bit_depth=6)
display = matrix.display

# -- Button (light-touch switch on A1, other leg to GND) -----------------------
button = digitalio.DigitalInOut(board.A1)
button.direction = digitalio.Direction.INPUT
button.pull = digitalio.Pull.UP   # reads False when pressed

# -- Pick filenames and publish target based on role ----------------------------
if BOARD_ROLE == "left":
    IDLE_FILE   = "ball-idle-left"      # ball idles near LEFT edge of left board
    KICK_FILE   = "ball-kick"           # ball rolls right, off the right edge
    ENTER_FILE  = "ball-enter-left"     # ball flies in from right, lands at left edge
    CORNER_FILE = "ball-corner-left"    # missed catch -> bottom-LEFT corner
    SEND_TO     = "right"
else:
    IDLE_FILE   = "ball-idle-right"     # ball idles near RIGHT edge of right board
    KICK_FILE   = "ball-kick-left"      # ball rolls left, off the left edge
    ENTER_FILE  = "ball-enter-right"    # ball flies in from left, lands at right edge
    CORNER_FILE = "ball-corner-right"   # missed catch -> bottom-RIGHT corner
    SEND_TO     = "left"

# -- Load all four animations at startup ---------------------------------------
def load_anim(filename):
    bit, pal = adafruit_imageload.load(
        f"/{filename}.bmp",
        bitmap=displayio.Bitmap,
        palette=displayio.Palette
    )
    frames = bit.width // MATRIX_W
    grid = displayio.TileGrid(
        bit, pixel_shader=pal,
        width=1, height=1,
        tile_height=MATRIX_H, tile_width=MATRIX_W,
        default_tile=0, x=0, y=0
    )
    print(f"Loaded {filename}.bmp  ({frames} frame{'s' if frames != 1 else ''})")
    return grid, frames

idle_grid,   idle_frames   = load_anim(IDLE_FILE)
kick_grid,   kick_frames   = load_anim(KICK_FILE)
enter_grid,  enter_frames  = load_anim(ENTER_FILE)
corner_grid, corner_frames = load_anim(CORNER_FILE)

# Blank black frame for when the ball is on the other board
blank_bitmap  = displayio.Bitmap(MATRIX_W, MATRIX_H, 1)
blank_palette = displayio.Palette(1)
blank_palette[0] = 0x000000
blank_grid = displayio.TileGrid(blank_bitmap, pixel_shader=blank_palette)

group = displayio.Group()
group.append(blank_grid)
display.root_group = group

def show(grid):
    if group[0] is not grid:
        group[0] = grid

def play_animation(grid, frames, speed):
    """Blocking animation -- button presses during this are not counted."""
    show(grid)
    for f in range(frames):
        grid[0] = f
        time.sleep(speed)

# -- WiFi -----------------------------------------------------------------------
def format_mac(mac_bytes):
    return ":".join("{:02X}".format(b) for b in mac_bytes)

mac_str = format_mac(wifi.radio.mac_address)
print("Board MAC: " + mac_str)
print("Register MAC at helix.bc.edu if on a managed campus network.")

def wifi_connect():
    ssid = os.getenv("CIRCUITPY_WIFI_SSID")
    password = os.getenv("CIRCUITPY_WIFI_PASSWORD")
    if not ssid:
        print("ERROR: CIRCUITPY_WIFI_SSID not set in settings.toml!")
        return False
    for attempt in range(1, WIFI_RETRY_LIMIT + 1):
        try:
            print(f"WiFi attempt {attempt}/{WIFI_RETRY_LIMIT} ('{ssid}')...")
            wifi.radio.connect(ssid, password)
            print("WiFi connected!  IP: " + str(wifi.radio.ipv4_address))
            return True
        except Exception as e:
            print(f"Attempt {attempt} failed: {e}")
            time.sleep(2)
    print("ERROR: Could not connect to WiFi.")
    return False

wifi_ok = wifi_connect()
if not wifi_ok:
    show(blank_grid)
    while True:
        print("Halted -- fix WiFi settings or register MAC, then press reset.")
        time.sleep(10)

pool    = socketpool.SocketPool(wifi.radio)
ssl_ctx = ssl.create_default_context()

# -- MQTT setup -----------------------------------------------------------------
aio_username = os.getenv("ADAFRUIT_AIO_USERNAME")
aio_key      = os.getenv("ADAFRUIT_AIO_KEY")
ball_feed    = f"{aio_username}/feeds/ball_position"
ball_get     = f"{ball_feed}/get"

retained_position            = None
incoming_ball                = False
waiting_for_initial_position = False

def request_current_position():
    global waiting_for_initial_position
    try:
        waiting_for_initial_position = True
        mqtt_client.publish(ball_get, "1")
        print("Requested current ball position via /get")
    except Exception as e:
        waiting_for_initial_position = False
        print(f"Could not request position: {e}")

def connected(client, userdata, flags, rc):
    print("Connected to Adafruit IO!")
    client.subscribe(ball_feed)
    request_current_position()

def disconnected(client, userdata, rc):
    print("Disconnected from Adafruit IO!")

def on_message(client, topic, message):
    global incoming_ball, retained_position, waiting_for_initial_position
    print(f"MQTT recv: {topic} = '{message}'")
    if topic != ball_feed:
        return
    if message not in ("left", "right"):
        print(f"Unexpected message: '{message}' -- ignoring")
        return
    retained_position = message
    if waiting_for_initial_position:
        waiting_for_initial_position = False
        print(f"Initial ball position from Adafruit IO: '{retained_position}'")
        return
    if message == BOARD_ROLE:
        incoming_ball = True

def mqtt_reconnect():
    wifi_connect()
    try:
        mqtt_client.connect()
    except Exception as e:
        print(f"MQTT reconnect failed: {e}")

def safe_publish(value):
    for attempt in range(1, 3):
        try:
            mqtt_client.publish(ball_feed, value)
            print(f"Published: ball -> '{value}'")
            return
        except Exception as e:
            print(f"Publish attempt {attempt} failed ({e}) -- reconnecting...")
            mqtt_reconnect()
    print("ERROR: Could not publish. Reset both boards to resync.")

mqtt_client = MQTT.MQTT(
    broker         = os.getenv("BROKER"),
    port           = int(os.getenv("PORT", "1883")),
    username       = aio_username,
    password       = aio_key,
    socket_pool    = pool,
    ssl_context    = ssl_ctx,
    socket_timeout = 0.05,
)

mqtt_client.on_connect    = connected
mqtt_client.on_disconnect = disconnected
mqtt_client.on_message    = on_message

print("Connecting to Adafruit IO...")
try:
    mqtt_client.connect()
except Exception as e:
    print(f"ERROR: Could not connect to Adafruit IO: {e}")
    print("Check ADAFRUIT_AIO_USERNAME / ADAFRUIT_AIO_KEY in settings.toml")

# Ask Adafruit IO for the current ball position and wait for the reply
print("Reading ball position from Adafruit IO...")
for _ in range(50):
    try:
        mqtt_client.loop(timeout=0.05)
    except Exception:
        pass
    if retained_position is not None:
        break
    time.sleep(0.1)

if retained_position is None:
    print("No ball position found -- first run, defaulting to 'left'")
    retained_position = "left"

# -- Initial state --------------------------------------------------------------
#
# States:
#   "absent"   -- ball is on the other board; this screen is blank
#   "catching" -- ball just arrived; catch window is open; 2-clicks catches it
#   "idle"     -- ball at center; 1-click kicks it (only reached on first boot)
#   "corner"   -- catch window missed; ball at corner; 1-click kicks it
#
state = "idle" if retained_position == BOARD_ROLE else "absent"
print(f"[{BOARD_ROLE}] Ball at '{retained_position}' -> starting state: '{state}'")

if state == "idle":
    idle_grid[0] = 0
    show(idle_grid)
else:
    show(blank_grid)

# -- Runtime tracking variables -------------------------------------------------
idle_index  = 0
last_idle_t = time.monotonic()

corner_index  = 0
last_corner_t = time.monotonic()

last_mqtt_t = time.monotonic()

# Catch window
catch_window_start = 0.0
catch_window_open  = False

# Click counting (for double-click catch detection)
click_count      = 0
first_click_time = 0.0

# -- Button state tracking ------------------------------------------------------
button_down        = not button.value
last_button_down   = button_down
ignore_press_until = 0.0

def update_button():
    """Call every loop iteration. Returns True on a fresh press edge."""
    global button_down, last_button_down
    now = time.monotonic()
    current = not button.value
    fresh_press = current and not last_button_down and now >= ignore_press_until
    last_button_down = button_down
    button_down = current
    return fresh_press

# -- Ball actions ---------------------------------------------------------------
def kick_ball():
    """Play kick-out animation, go absent, publish to other board."""
    global state, ignore_press_until, click_count, catch_window_open
    print(f"[{BOARD_ROLE}] Kicking ball to '{SEND_TO}'...")
    play_animation(kick_grid, kick_frames, WALK_SPEED)
    show(blank_grid)
    state            = "absent"
    click_count      = 0
    catch_window_open = False
    ignore_press_until = time.monotonic() + BUTTON_LOCKOUT
    safe_publish(SEND_TO)

def start_catching():
    """Open catch window after enter animation; show ball in center."""
    global state, catch_window_start, catch_window_open, click_count, first_click_time
    global idle_index, last_idle_t
    state              = "catching"
    catch_window_start = time.monotonic()
    catch_window_open  = True
    click_count        = 0
    first_click_time   = 0.0
    idle_index         = 0
    idle_grid[0]       = 0
    last_idle_t        = time.monotonic()
    show(idle_grid)
    print(f"[{BOARD_ROLE}] Catch window open -- {CATCH_WINDOW}s to double-click!")

def go_corner():
    """Catch window missed -- ball settles at corner."""
    global state, catch_window_open, corner_index, last_corner_t
    state             = "corner"
    catch_window_open = False
    corner_index      = 0
    corner_grid[0]    = 0
    last_corner_t     = time.monotonic()
    show(corner_grid)
    print(f"[{BOARD_ROLE}] Catch missed -- ball at corner. 1-click to kick.")

# -- Main loop ------------------------------------------------------------------
print(f"[{BOARD_ROLE}] Ready!")

while True:
    now     = time.monotonic()
    pressed = update_button()

    # -- MQTT poll ----------------------------------------------------------------
    if (now - last_mqtt_t) >= MQTT_INTERVAL:
        try:
            mqtt_client.loop(timeout=0.05)
        except Exception as e:
            print(f"MQTT loop error ({e}) -- reconnecting...")
            try:
                mqtt_reconnect()
            except Exception as e2:
                print(f"Reconnect also failed: {e2}")
        last_mqtt_t = time.monotonic()

    # ----------------------------------------------------------------------------
    if state == "absent":
        # Waiting for ball to arrive from the other board
        if incoming_ball:
            incoming_ball = False
            print(f"[{BOARD_ROLE}] Ball incoming! Playing enter animation...")
            play_animation(enter_grid, enter_frames, WALK_SPEED)
            start_catching()

    # ----------------------------------------------------------------------------
    elif state == "catching":
        # Animate idle while catch window is open
        if (now - last_idle_t) >= IDLE_SPEED:
            idle_grid[0] = idle_index
            idle_index   = (idle_index + 1) % idle_frames
            last_idle_t  = now

        # Count clicks for double-click catch
        if pressed:
            if click_count == 0:
                # First click in sequence
                click_count      = 1
                first_click_time = now
                print(f"[{BOARD_ROLE}] Click 1 of 2 - press again within {DOUBLE_CLICK_WINDOW}s to catch!")
            elif click_count == 1:
                elapsed = now - first_click_time
                if elapsed <= DOUBLE_CLICK_WINDOW:
                    # -- CAUGHT! Immediately return-kick ---------------------
                    print(f"[{BOARD_ROLE}] CAUGHT in {elapsed:.2f}s -- kicking back!")
                    click_count       = 0
                    catch_window_open = False
                    kick_ball()
                else:
                    # Second click came too late -- reset counter, start fresh
                    click_count      = 1
                    first_click_time = now
                    print(f"[{BOARD_ROLE}] Second click was {elapsed:.2f}s late (limit {DOUBLE_CLICK_WINDOW}s) - resetting.")

        # Catch window expiry check
        if catch_window_open and (now - catch_window_start) >= CATCH_WINDOW:
            go_corner()

    # ----------------------------------------------------------------------------
    elif state == "idle":
        # Ball sitting at center on first boot; animate & wait for a kick
        if (now - last_idle_t) >= IDLE_SPEED:
            idle_grid[0] = idle_index
            idle_index   = (idle_index + 1) % idle_frames
            last_idle_t  = now

        if pressed:
            kick_ball()

    # ----------------------------------------------------------------------------
    elif state == "corner":
        # Catch window expired -- ball idles at corner until kicked
        if (now - last_corner_t) >= CORNER_SPEED:
            corner_grid[0] = corner_index
            corner_index   = (corner_index + 1) % corner_frames
            last_corner_t  = now

        if pressed:
            kick_ball()
