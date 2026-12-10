import os
import asyncio
import gc
import math
import re
import threading
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, UploadFile, File
from fastapi.middleware.cors import CORSMiddleware
from faster_whisper import WhisperModel
import json
import uuid
import numpy as np
import torch
from  utils import  download_audio, load_audio_to_numpy
import shutil

GLOBAL_MODEL = None
CURRENT_MODEL_SIZE = "large-v3"
model_map = {
    "large-v3" : "large-v3",
    "medium" : "medium",
    "small" : "small",
    "tiny" : "tiny"
}
LOCAL_MODEL_DIR = "./models"

if torch.cuda.is_available():
    device = "cuda"
    compute_type = "float16"
else:
    device = "cpu"
    compute_type = "int8"

app = FastAPI()
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # Allows all origins
    allow_credentials=False,  # wildcard origins cannot be used with credentials; no cookies are used
    allow_methods=["*"],  # Allows all methods
    allow_headers=["*"],  # Allows all headers
)

def safe_next(iterator):
    try:
        return next(iterator)
    except StopIteration:
        return None

_MODEL_LOCK = threading.Lock()
_UPLOAD_RE = re.compile(r"^[0-9a-fA-F-]{36}_.+")
_TEMP_AUDIO_RE = re.compile(r"^temp_[0-9a-fA-F-]{36}\.m4a$")

def parse_timestamp(value):
    """Return a finite, non-negative timestamp, or None if invalid."""
    if isinstance(value, bool):
        return None
    try:
        ts = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(ts) or ts < 0:
        return None
    return ts

def is_uploaded_file_path(file_path):
    """Only files created by /upload (uuid_name in the working dir) may be loaded."""
    return (
        isinstance(file_path, str)
        and os.path.basename(file_path) == file_path
        and bool(_UPLOAD_RE.match(file_path))
        and os.path.isfile(file_path)
    )

def remove_owned_file(file_path):
    """Delete only files this server created (uploads / downloaded temp audio)."""
    if not file_path or not isinstance(file_path, str):
        return
    name = os.path.basename(file_path)
    if name != file_path or not (_UPLOAD_RE.match(name) or _TEMP_AUDIO_RE.match(name)):
        return
    try:
        os.remove(file_path)
    except OSError:
        pass

def load_model(size_name):
    global GLOBAL_MODEL, CURRENT_MODEL_SIZE
    if not isinstance(size_name, str) or size_name not in model_map:
        return False
    # Serialize switches: concurrent connections must not race the global swap.
    with _MODEL_LOCK:
        return _load_model_locked(size_name)

def _load_model_locked(size_name):
    global GLOBAL_MODEL, CURRENT_MODEL_SIZE
    print(f"Loading {size_name}...")
    try:
        model_path = f"{LOCAL_MODEL_DIR}/{size_name}"
        model_source = model_path if os.path.exists(model_path) else size_name
        new_model = WhisperModel(model_source, device=device, compute_type=compute_type)
    except Exception:
        return False

    old_model = GLOBAL_MODEL
    GLOBAL_MODEL = new_model
    CURRENT_MODEL_SIZE = model_map[size_name]
    if old_model is not None:
        del old_model
        gc.collect()
        if torch.cuda.is_available(): torch.cuda.empty_cache()
    return True

load_model("large-v3") 

async def ensure_model(websocket, stream_state, requested):
    """Switch model if needed. False means caller must abort the load."""
    if requested is not None and (not isinstance(requested, str) or requested not in model_map):
        await websocket.send_json({"status": "Error: Invalid model size"})
        return False
    target = requested or stream_state["model_size"]
    if GLOBAL_MODEL is not None and target == CURRENT_MODEL_SIZE:
        stream_state["model_size"] = target
        return True
    await websocket.send_json({"status": f"Switching to {target}..."})
    success = await asyncio.to_thread(load_model, target)
    if success:
        stream_state["model_size"] = target
        await websocket.send_json({"status": "New Model Ready", "model_size": target})
        return True
    stream_state["model_size"] = CURRENT_MODEL_SIZE
    await websocket.send_json({"status": "Failed to change Model size", "model_size": CURRENT_MODEL_SIZE})
    if GLOBAL_MODEL is None:
        await websocket.send_json({"status": "Error: Model not available"})
        return False
    return True  # fall back to the previously loaded model

@app.post("/upload")
async def upload_file(file: UploadFile = File(...)):
    try:
        file_id = str(uuid.uuid4())
        safe_filename = os.path.basename((file.filename or "upload").replace("\\", "/"))
        if safe_filename in ("", ".", ".."):
            safe_filename = "upload"
        file_path = f"{file_id}_{safe_filename}"

        def _save():
            with open(file_path, 'wb+') as buffer:
                shutil.copyfileobj(file.file, buffer)
        await asyncio.to_thread(_save)

        return {"status" : "success", "file_path" : file_path}
    except Exception as e:
        return {"status" : "error", "message" : str(e)}

@app.websocket("/ws/translate")
async def websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    audio_file = None
    audio_array = None
    transcription_task = None

    stream_state = {
                    "last_processed_time": 0.0,
                    "rolling_transcript": "",
                    "static_context": "",
                    "language" : "zh",
                    "model_size" : CURRENT_MODEL_SIZE,
                    "accuracy_mode": "maximum",
                    "url" : "",
                    "session_id" : None,
                    "is_completed": False,
                    "aligned_transcript": [],
                    }

    async def cancel_transcription():
        nonlocal transcription_task
        if transcription_task and not transcription_task.done():
            transcription_task.cancel()
            try:
                await transcription_task
            except asyncio.CancelledError:
                pass

    def apply_config(command):
        if command.get("language"):
            stream_state["language"] = command["language"]
        if command.get("context"):
            stream_state["static_context"] = command["context"]
        if command.get("accuracy_mode") in ("maximum", "balanced"):
            stream_state["accuracy_mode"] = command["accuracy_mode"]

    def ready_payload(duration):
        return {
            "status": "Ready to play",
            "duration": duration,
            "language": stream_state["language"],
            "context": stream_state["static_context"],
            "model_size": stream_state["model_size"],
            "accuracy_mode": stream_state["accuracy_mode"],
        }

    try:
        while True:
            data = await websocket.receive_text()
            try:
                command = json.loads(data)
            except (ValueError, TypeError):
                await websocket.send_json({"status": "Error: Invalid message"})
                continue
            if not isinstance(command, dict):
                await websocket.send_json({"status": "Error: Invalid message"})
                continue
            action = command.get("action")

            # Validate before cancelling a running stream or switching models,
            # so a malformed command cannot kill healthy playback.
            start_time = 0.0
            if action in {"load_video", "load_file", "change_language", "translate"}:
                start_time = parse_timestamp(command.get("timestamp", 0.0))
                if start_time is None:
                    await websocket.send_json({"status": "Error: Invalid timestamp"})
                    continue
                invalid_field = next(
                    (f for f in ("language", "context")
                     if command.get(f) is not None and not isinstance(command[f], str)),
                    None,
                )
                if invalid_field:
                    await websocket.send_json({"status": f"Error: Invalid {invalid_field}"})
                    continue

            if action == "change_language":
                new_lang = command.get("language")
                if not new_lang:
                    await websocket.send_json({"status": "Error: Invalid language"})
                    continue
                if new_lang == stream_state["language"]:
                    # Nothing to restart; do not cancel the running stream.
                    await websocket.send_json({"status": "Language Changed", "language": new_lang})
                    continue
                await cancel_transcription()
                stream_state["language"] = new_lang
                stream_state["is_completed"] = False
                stream_state["aligned_transcript"] = []
                await websocket.send_json({"status": "Language Changed", "language": new_lang})
                if audio_array is not None:
                    transcription_task = asyncio.create_task(
                        run_transcription(websocket, GLOBAL_MODEL, audio_array, start_time, stream_state)
                    )
                continue

            if action in {"load_video", "load_file", "translate"}:
                await cancel_transcription()

            if action == "load_video":
                if not await ensure_model(websocket, stream_state, command.get("model_size")):
                    continue

                url = command.get("url")
                if not isinstance(url, str) or not url:
                    await websocket.send_json({"status": "Invalid URL", "url": url if isinstance(url, str) else None})
                    continue
                stream_state["url"] = url
                await websocket.send_json({"status": "Downloading Audio...", "url": url})
                stream_state["session_id"] = str(uuid.uuid4())

                new_audio_file = None
                try:
                    new_audio_file = await asyncio.to_thread(download_audio, url, stream_state["session_id"])
                    new_audio_array = await asyncio.to_thread(load_audio_to_numpy, new_audio_file) if new_audio_file else None
                except Exception as e:
                    remove_owned_file(new_audio_file)
                    await websocket.send_json({"status": "Error loading audio", "message": str(e)})
                    continue

                if new_audio_file is None or new_audio_array is None or len(new_audio_array) == 0:
                    remove_owned_file(new_audio_file)
                    await websocket.send_json({
                        "status": "Error loading audio",
                        "message": "Could not download or decode audio"
                    })
                    continue

                remove_owned_file(audio_file)
                audio_file, audio_array = new_audio_file, new_audio_array
                apply_config(command)
                stream_state["is_completed"] = False
                stream_state["aligned_transcript"] = []
                transcription_task = asyncio.create_task(
                    run_transcription(websocket, GLOBAL_MODEL, audio_array, start_time, stream_state)
                )
                await websocket.send_json(ready_payload(len(audio_array) / 16000.0))

            elif action == "load_file":
                if not await ensure_model(websocket, stream_state, command.get("model_size")):
                    continue

                file_path = command.get("file_path")
                if not is_uploaded_file_path(file_path):
                    await websocket.send_json({"status": "Error: File not found on server"})
                    continue

                stream_state["url"] = "Local File"
                stream_state["session_id"] = str(uuid.uuid4())
                try:
                    new_audio_array = await asyncio.to_thread(load_audio_to_numpy, file_path)
                except Exception as e:
                    remove_owned_file(file_path)
                    await websocket.send_json({"status": "Error processing audio", "message": str(e)})
                    continue

                if new_audio_array is None or len(new_audio_array) == 0:
                    remove_owned_file(file_path)
                    await websocket.send_json({"status": "Error processing audio", "message": "Could not decode audio"})
                    continue

                if audio_file != file_path:
                    remove_owned_file(audio_file)
                audio_file, audio_array = file_path, new_audio_array
                apply_config(command)
                stream_state["is_completed"] = False
                stream_state["aligned_transcript"] = []
                transcription_task = asyncio.create_task(
                    run_transcription(websocket, GLOBAL_MODEL, audio_array, start_time, stream_state)
                )
                await websocket.send_json(ready_payload(len(audio_array) / 16000.0))

            elif action == "init_config":
                await websocket.send_json({
                    "type" : "config",
                    "model_size" : CURRENT_MODEL_SIZE,
                    "accuracy_mode": stream_state["accuracy_mode"]
                })

            elif action == "translate":
                if audio_array is None:
                    await websocket.send_json({"status": "Error: No audio loaded"})
                    continue
                stream_state["is_completed"] = False
                stream_state["aligned_transcript"] = []
                transcription_task = asyncio.create_task(
                    run_transcription(websocket, GLOBAL_MODEL, audio_array, start_time, stream_state)
                )
                await websocket.send_json({
                    "status" : "Started translation",
                    "start_time" : start_time,
                    "language" : stream_state["language"],
                    "context" : stream_state["static_context"],
                    "model_size" : stream_state["model_size"],
                    "accuracy_mode" : stream_state["accuracy_mode"]
                })

            elif action == "extract_transcript":
                if stream_state.get("is_completed") and stream_state.get("aligned_transcript"):
                    import io
                    import csv

                    output = io.StringIO()
                    writer = csv.writer(output)
                    writer.writerow(["Start Time (s)", "End Time (s)", f"Original ({stream_state['language']})", "Translated (English)"])
                    for seg in stream_state["aligned_transcript"]:
                        writer.writerow([
                            f"{seg['start']:.2f}",
                            f"{seg['end']:.2f}",
                            seg["original"].strip(),
                            seg["translated"].strip()
                        ])

                    await websocket.send_json({
                        "type": "transcript_csv",
                        "csv_data": output.getvalue()
                    })
                else:
                    await websocket.send_json({
                        "type": "error",
                        "message": "Transcription not completed yet"
                    })

    except WebSocketDisconnect:
        print("Client disconnected")
    finally:
        if transcription_task:
            transcription_task.cancel()
        remove_owned_file(audio_file)


async def run_transcription(websocket: WebSocket, model: WhisperModel, audio_array: np.ndarray, start_time: float, stream_state: dict):
    language = stream_state.get("language", "zh")
    context = stream_state.get("static_context", "")
    accuracy_mode = stream_state.get("accuracy_mode", "maximum")
    
    orig_task = None
    try:
        parsed = parse_timestamp(start_time)
        if parsed is None:
            await websocket.send_json({"status": "Error: Invalid timestamp"})
            return
        start_time = parsed
        if model is None:
            await websocket.send_json({"status": "Error: Model not available"})
            return
        start_sample = int(start_time * 16000)
        if audio_array is None or len(audio_array) == 0 or start_sample >= len(audio_array):
            await websocket.send_json({"type": "silence", "start": start_time, "end": start_time + 1})
            return
        
        audio_slice = audio_array[start_sample:]
 
        if accuracy_mode == "balanced":
            transcribe_kwargs = {
                "beam_size": 5,
                "patience": 1.0,
                "best_of": 1,
                "temperature": [0.0, 0.2, 0.4],
                "vad_filter": True,
                "vad_parameters": dict(
                    threshold=0.6,
                ),
                "no_speech_threshold": 0.8,
                "initial_prompt": context,
                "condition_on_previous_text": False
            }
        else:
            # default to maximum accuracy
            transcribe_kwargs = {
                "beam_size": 10,
                "patience": 2.0,
                "best_of": 5,
                "temperature": [0.0, 0.2, 0.4, 0.6, 0.8, 1.0],
                "vad_filter": True,
                "vad_parameters": dict(
                    threshold=0.6,
                    min_speech_duration_ms=250,
                    speech_pad_ms=400
                ),
                "no_speech_threshold": 0.8,
                "initial_prompt": context,
                "condition_on_previous_text": False
            }

        # Start original language transcription in background thread
        def _run_transcribe():
            try:
                segments, _ = model.transcribe(
                    audio_slice,
                    task="transcribe",
                    language=language,
                    **transcribe_kwargs
                )
                return [{"start": s.start, "end": s.end, "text": s.text} for s in segments]
            except Exception as e:
                print(f"Transcribe background error: {e}")
                return []

        orig_task = asyncio.create_task(asyncio.to_thread(_run_transcribe))

        # Start translation generator
        def _init_generator():
            segments, _ = model.transcribe(
                audio_slice,
                task="translate",
                language=language,
                **transcribe_kwargs
            )
            return segments
        
        segment_generator = await asyncio.to_thread(_init_generator)
        translated_segments = []

        while True:
            if websocket.client_state.name != "CONNECTED" : break

            segment = await asyncio.to_thread(safe_next, segment_generator)
            if segment is None:
                # Wait for the background original language transcription to finish
                orig_segments = await orig_task
                
                # Align transcribed (original) and translated (English) segments
                aligned = []
                for orig in orig_segments:
                    best_trans = None
                    best_overlap = 0.0
                    orig_start_real = orig["start"] + start_time
                    orig_end_real = orig["end"] + start_time
                    
                    for trans in translated_segments:
                        overlap = max(0.0, min(orig_end_real, trans["end"]) - max(orig_start_real, trans["start"]))
                        if overlap > best_overlap:
                            best_overlap = overlap
                            best_trans = trans
                    
                    aligned.append({
                        "start": orig_start_real,
                        "end": orig_end_real,
                        "original": orig["text"],
                        "translated": best_trans["text"] if best_trans else ""
                    })
                
                stream_state["aligned_transcript"] = aligned
                stream_state["is_completed"] = True
                
                await websocket.send_json({
                    "type": "completed",
                    "duration": len(audio_array) / 16000.0
                })
                return

            real_start = segment.start + start_time
            real_end = segment.end + start_time
            
            payload = {
                "type" : "subtitle",
                "start" : real_start,
                "end" : real_end,
                "text" : segment.text,
                "language" : language
            }
            translated_segments.append(payload)
            await websocket.send_json(payload)

    except asyncio.CancelledError:
        print("Transcription task cancelled")
        raise # Re-raise to ensure proper task cleanup
    except Exception as e:
        print(f"Transcribe Error: {e}")
        try:
            await websocket.send_json({"status": "Error: Transcription failed", "message": str(e)})
        except Exception:
            pass
    finally:
        # Note: cancelling a to_thread task does not stop the worker thread
        # already inside model.transcribe(); it only drops its result.
        if orig_task and not orig_task.done():
            orig_task.cancel()

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)