from utils import BASE_DIR, WINDOW_TITLE, focus_nms, log, send_key
from nms_bot import (
    PLANET_LOAD_SECONDS,
    STATE_FILE,
    get_runtime_game_state,
    set_runtime_game_state,
)
from datetime import date
import json
import obsws_python as obs
import subprocess
import pyautogui
import argparse
import win32gui
import time
import glob
import sys
import os


# ─────────────────────────────────────────────────────────────
# CONFIG
# ─────────────────────────────────────────────────────────────
WAIT_FOR_MODE_SELECT = 35

WAIT_FOR_GAME_LOAD = 90
QUICK_LOAD_LOG = os.path.join(BASE_DIR, "nmspy_mods", "quick_load.log")

VENV_PY = os.path.join(BASE_DIR, "venv", "Scripts", "python.exe")

DEV_SERVER_CMD = [VENV_PY, "dev_server.py", "--startup"]
TWITCH_BOT_CMD = [VENV_PY, "nms_twitch_bot.py"]
DEV_SERVER_URL = "http://127.0.0.1:5050"

OBS_DIR = r"C:\Program Files\obs-studio"
OBS_EXE = os.path.join(OBS_DIR, "bin", "64bit", "obs64.exe")
OBS_LOG_DIR = os.path.join(os.path.expandvars("%APPDATA%"), "obs-studio", "logs")
OBS_INIT_WAIT = 10
OBS_RETRY_WAIT = 10
OBS_MAX_RETRIES = 5
OBS_GAMEPLAY_SCENE = "No Mans Walk"
OBS_POSTER_SCENE = "No Mans Walk Poster"
OBS_WALLPAPER = "NMS Wallpaper"
OBS_STATUS_INPUT = "No Mans Walk Poster Status"
STARTUP_STATUS = "Starting up - No Man's Walk will be online shortly"
STANDBY_STATUS = "Galactic walkin' soon..."

VIRTUAL_AUDIO_DEVICE = "VB-Audio Virtual Cable"
SOUNDVOLUMEVIEW_PATH = r"C:\NoMansWalk\utilities\SoundVolumeView\SoundVolumeView.exe"

NMS_EXE_NAME = "NMS.exe"
NMS_LAUNCH_TIMEOUT = 90   
NMS_POLL_INTERVAL = 3    
NMS_MAX_RETRIES = 3    


# ─────────────────────────────────────────────────────────────
# OBS
# ─────────────────────────────────────────────────────────────
def is_process_running(process_name):
    import psutil
    for proc in psutil.process_iter(["name"]):
        if process_name.lower() in (proc.info["name"] or "").lower():
            return True
    return False


def _obs_log_since(since):
    logs = glob.glob(os.path.join(OBS_LOG_DIR, "*.txt"))
    recent = [p for p in logs if os.path.getmtime(p) >= since]
    pool = recent or logs
    return max(pool, key=os.path.getmtime) if pool else None


def _obs_log_has(log_path, *fragments):
    try:
        content = open(log_path, encoding="utf-8", errors="ignore").read().lower()
        return any(f.lower() in content for f in fragments)
    except OSError:
        return False


def _wait_for_obs_ready(ws, timeout=30, interval=2):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            ws.get_version()
            return True
        except Exception:
            time.sleep(interval)
    return False
    

def _start_stream_with_retry(ws, retries=5, interval=2):
    for i in range(retries):
        try:
            ws.start_stream()
            return True
        except Exception as e:
            if "207" in str(e) or "not ready" in str(e).lower():
                log(f"OBS not ready yet, retrying in {interval}s... ({i+1}/{retries})")
                time.sleep(interval)
            else:
                raise
    return False


def _configure_obs_poster(ws):
    scenes = {scene["sceneName"] for scene in ws.get_scene_list().scenes}
    if OBS_POSTER_SCENE not in scenes:
        ws.create_scene(OBS_POSTER_SCENE)

    poster_items = {
        item["sourceName"]: item["sceneItemId"]
        for item in ws.get_scene_item_list(OBS_POSTER_SCENE).scene_items
    }
    if OBS_WALLPAPER not in poster_items:
        wallpaper_id = ws.create_scene_item(OBS_POSTER_SCENE, OBS_WALLPAPER, True).scene_item_id
        width = ws.get_video_settings().base_width
        height = ws.get_video_settings().base_height
        ws.set_scene_item_transform(OBS_POSTER_SCENE, wallpaper_id, {
            "boundsType": "OBS_BOUNDS_SCALE_OUTER",
            "boundsWidth": width,
            "boundsHeight": height,
            "boundsAlignment": 0,
            "alignment": 5,
        })
        ws.set_scene_item_index(OBS_POSTER_SCENE, wallpaper_id, 0)

    video = ws.get_video_settings()
    loaded_today = get_runtime_game_state().get("last_game_load_date") == date.today().isoformat()
    settings = {
        "text": STANDBY_STATUS if loaded_today else STARTUP_STATUS,
        "font": {"face": "Segoe UI", "style": "Bold",
                 "size": max(16, round(video.base_width * 0.035)), "flags": 1},
        "color": 0xE9F5FF,
        "outline": True,
        "outline_color": 0x181311,
        "outline_size": max(2, round(video.base_width * 0.002)),
        "bk_opacity": 0,
    }
    status_id = poster_items.get(OBS_STATUS_INPUT)
    if status_id is None:
        status_id = ws.create_input(
            OBS_POSTER_SCENE, OBS_STATUS_INPUT, "text_gdiplus_v3", settings, True
        ).scene_item_id
    else:
        ws.set_input_settings(OBS_STATUS_INPUT, settings, True)
    ws.set_scene_item_transform(OBS_POSTER_SCENE, status_id, {
        "alignment": 10,
        "positionX": round(video.base_width * 0.97),
        "positionY": round(video.base_height * 0.95),
    })
    for scene in (OBS_POSTER_SCENE, OBS_GAMEPLAY_SCENE):
        ws.set_scene_scene_transition_override(scene, "Fade", 600)


def _show_obs_poster(ws):
    try:
        _configure_obs_poster(ws)
        ws.set_current_program_scene(OBS_POSTER_SCENE)
    except Exception as exc:
        log(f"WARNING: Could not set up the OBS poster: {exc}")
        return False
    return True


def start_obs():
    """Launch OBS and wait for the stream to be live."""
    if is_process_running("obs64.exe"):
        log("OBS is already running.")
        ws = obs.ReqClient(host="localhost", port=4455, password="")
        return ws if _show_obs_poster(ws) else None

    obs_args = [OBS_EXE, "--multi", "--minimize-to-tray",
                "--disable-missing-files-check", "--disable-updater"]

    for attempt in range(1, OBS_MAX_RETRIES + 1):
        log(f"Starting OBS (attempt {attempt}/{OBS_MAX_RETRIES})...")
        launch_time = time.time()
        subprocess.Popen(obs_args, cwd=os.path.dirname(OBS_EXE),
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        time.sleep(OBS_INIT_WAIT)
        obs_log = _obs_log_since(launch_time)

        if obs_log and _obs_log_has(obs_log, "nvenc not supported",
                                    "encoder type 'obs_nvenc_h264_tex' not available",
                                    "failed to initialize module 'obs-nvenc.dll'"):
            log(f"NVENC failure detected (attempt {attempt}), retrying in {OBS_RETRY_WAIT}s...")
            subprocess.run(["taskkill", "/F", "/IM", "obs64.exe"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            time.sleep(OBS_RETRY_WAIT)
            continue

        ws = obs.ReqClient(host="localhost", port=4455, password="")
        if not _wait_for_obs_ready(ws):
            log("ERROR: OBS websocket connected but OBS never became ready.")
            return
        poster_ready = _show_obs_poster(ws)
        if not _start_stream_with_retry(ws):
            log("ERROR: Failed to start stream after retries.")
            return
        log("OBS stream live.")
        return ws if poster_ready else None

    log(f"ERROR: OBS failed to start with NVENC after {OBS_MAX_RETRIES} attempts.")


def set_nms_audio_device():
    """Route NMS audio output to the virtual cable so only game audio hits the stream."""
    try:
        subprocess.run(
            [SOUNDVOLUMEVIEW_PATH, "/SetAppDefault", VIRTUAL_AUDIO_DEVICE, "1", "NMS.exe"],
            shell=True,
        )
        log(f"Set NMS audio output to {VIRTUAL_AUDIO_DEVICE}.")
    except Exception as e:
        log(f"Failed to set NMS audio device: {e}")


# ─────────────────────────────────────────────────────────────
# NMS helpers
# ─────────────────────────────────────────────────────────────
def get_processes_by_name(process_name):
    import psutil

    matches = []
    for proc in psutil.process_iter(["pid", "name"]):
        try:
            if (proc.info["name"] or "").lower() == process_name.lower():
                matches.append(proc)
        except psutil.Error:
            pass
    return matches


def nms_window_exists():
    return bool(win32gui.FindWindow(None, WINDOW_TITLE))


def kill_nms():
    if is_process_running(NMS_EXE_NAME):
        log("Killing existing/partial NMS.exe before retry...")
        subprocess.run(
            ["taskkill", "/F", "/IM", NMS_EXE_NAME],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        time.sleep(5)


def wait_for_nms_ready(timeout):
    deadline = time.time() + timeout

    while time.time() < deadline:
        procs = get_processes_by_name(NMS_EXE_NAME)

        if procs and nms_window_exists():
            pid = procs[0].pid
            log(f"NMS.exe confirmed running with window (PID {pid}).")
            return True

        time.sleep(NMS_POLL_INTERVAL)

    return False


def wait_for_fresh_state(timeout=60, since=0):
    deadline = time.time() + timeout

    while time.time() < deadline:
        try:
            if os.path.exists(STATE_FILE):
                modified = os.path.getmtime(STATE_FILE)
                if modified >= since and time.time() - modified < 10:
                    with open(STATE_FILE, encoding="utf-8") as state_file:
                        state = json.load(state_file)
                    if state.get("state") in {"ON_FOOT", "IN_COCKPIT"}:
                        log("Fresh NMS gameplay state confirmed.")
                        return True
        except (OSError, ValueError):
            pass

        time.sleep(2)

    log("WARNING: NMS state file did not become fresh in time.")
    return False


def wait_for_save_selection(log_offset, deadline):
    """Wait for Quick Load to confirm it requested a save load."""
    while time.monotonic() < deadline:
        try:
            with open(QUICK_LOAD_LOG, "rb") as quick_load_log:
                quick_load_log.seek(log_offset)
                if any(b"  Loading slot " in line for line in quick_load_log):
                    return True
        except OSError:
            pass
        time.sleep(0.25)
    log("WARNING: Quick Load did not confirm save selection.")
    return False


def _fade_to_gameplay(ws):
    try:
        ws.set_current_program_scene(OBS_GAMEPLAY_SCENE)
        log("OBS fading to gameplay.")
        return True
    except Exception as exc:
        log(f"WARNING: Could not switch OBS to gameplay: {exc}")
        return False


def launch_nms_with_retry():
    """
    Launch NMS through pymhf and require both:
    - NMS.exe is running
    - the No Man's Sky window exists

    Retries cleanly if Steam/pymhf fails to fully start the game.
    """
    for attempt in range(1, NMS_MAX_RETRIES + 1):
        log(f"Launching NMS (attempt {attempt}/{NMS_MAX_RETRIES})...")

        kill_nms()

        launcher_proc = subprocess.Popen(
            [os.path.join("venv", "Scripts", "pymhf.exe"), "run", "nmspy"],
            cwd=BASE_DIR,
        )

        if wait_for_nms_ready(NMS_LAUNCH_TIMEOUT):
            return launcher_proc

        log(
            f"NMS did not fully start within {NMS_LAUNCH_TIMEOUT}s. "
            "Terminating launcher and retrying..."
        )

        try:
            launcher_proc.terminate()
            launcher_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            launcher_proc.kill()

        kill_nms()

    raise RuntimeError(f"NMS failed to fully launch after {NMS_MAX_RETRIES} attempts.")


def teleport_to_new_planet():
    """Focus NMS, send the teleport key, and wait for the planet to load."""
    log("Teleporting to new planet before stream starts...")
    hwnd, _ = focus_nms()
    if not hwnd:
        log("WARNING: Could not focus NMS for teleport — skipping.")
        return
    send_key("o", 0.1)
    log(f"Teleport key sent. Waiting {PLANET_LOAD_SECONDS}s for planet to load...")
    time.sleep(PLANET_LOAD_SECONDS)
    log("Planet load wait complete.")


def parse_args():
    p = argparse.ArgumentParser()
    p.add_argument("--mode", choices=["dev", "twitch"], default="dev")
    return p.parse_args()


# ─────────────────────────────────────────────────────────────
# MAIN
# ─────────────────────────────────────────────────────────────
def main():
    args = parse_args()
    control_mode = args.mode
    obs_client = None

    set_runtime_game_state(planet_loading=True, startup_ready=False)

    if control_mode == "dev":
        log("Starting dev server...")
        proc = subprocess.Popen(DEV_SERVER_CMD, cwd=BASE_DIR)
        log(f"Dev server started (PID {proc.pid})")
    else:
        log("Starting Twitch bot...")
        proc = subprocess.Popen(TWITCH_BOT_CMD, cwd=BASE_DIR)
        log(f"Twitch bot started (PID {proc.pid})")

    if control_mode == "twitch":
        log("Starting OBS before NMS so Game Capture hook attaches cleanly...")
        # set_nms_audio_device()
        obs_client = start_obs()
        time.sleep(10)  # let OBS fully settle before NMS creates its DX context

    nmspy_proc = launch_nms_with_retry()
    log("NMS launch confirmed.")

    log(f"Waiting {WAIT_FOR_MODE_SELECT}s...")
    time.sleep(WAIT_FOR_MODE_SELECT)

    log("Sending quick_load key (F12)...")
    try:
        log_offset = os.path.getsize(QUICK_LOAD_LOG)
    except OSError:
        log_offset = 0
    load_requested_at = time.time()
    load_deadline = time.monotonic() + WAIT_FOR_GAME_LOAD
    send_key("f12", 0.1)

    faded_to_gameplay = False
    if obs_client is not None and wait_for_save_selection(log_offset, load_deadline):
        faded_to_gameplay = _fade_to_gameplay(obs_client)

    log(f"Waiting {WAIT_FOR_GAME_LOAD}s for game load...")
    time.sleep(max(0, load_deadline - time.monotonic()))

    gameplay_loaded = wait_for_fresh_state(timeout=60, since=load_requested_at)
    if gameplay_loaded:
        set_runtime_game_state(last_game_load_date=date.today().isoformat())
        if obs_client is not None:
            if not faded_to_gameplay:
                _fade_to_gameplay(obs_client)
            try:
                obs_client.set_input_settings(OBS_STATUS_INPUT, {"text": STANDBY_STATUS}, True)
            except Exception as exc:
                log(f"WARNING: Could not update OBS poster status: {exc}")

    log("Disabling HUD via hud_toggle mod...")
    send_key("f5", 0.1)

    log("Toggling music with the 'm' key...")
    send_key("m", 0.1)

    if control_mode == "dev":
        log("Dev mode — skipping OBS and Twitch bot.")

    set_runtime_game_state(planet_loading=False, startup_ready=True)
    log("Startup sequence complete.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("Interrupted by user.")
        sys.exit(0)
    except pyautogui.FailSafeException:
        log("PyAutoGUI failsafe triggered.")
        sys.exit(1)
