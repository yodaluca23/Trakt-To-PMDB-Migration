import os
import json
from time import sleep
import queue
import threading
import traceback
from datetime import datetime, timedelta, timezone
from main import check_pmdb_token, sync_lists, sync_resume_points, sync_movie_watch_history, sync_show_watch_history, sync_dropped_shows, sync_watchlist, build_sync_context, version
from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Cookie, Response, status, Request
from fastapi.staticfiles import StaticFiles
from fastapi.responses import StreamingResponse
import base64
from pydantic import BaseModel
from uuid import uuid4
from cryptography.fernet import Fernet
from contextlib import asynccontextmanager
import asyncio
import gc
import ctypes
from dotenv import load_dotenv
import secrets
from altcha import (
    Challenge,
    Payload,
    create_challenge,
    verify_solution,
)
from cachetools import TTLCache

load_dotenv()

# Define SIGTERM handler
shutdown_requested = threading.Event()

@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    shutdown_requested.set()
    print("Shutdown signal received, waiting for running jobs to complete...")

    while True:
        with jobs_lock:
            remaining = len(running_jobs)
        if remaining == 0:
            print("All migration jobs completed, shutting down.")
            break
        print(f"Shutdown waiting for {remaining} running migration job(s)...")
        await asyncio.sleep(5)  # Wait before checking again

app = FastAPI(lifespan=lifespan)
load_dotenv()
running_jobs = []  # List to keep track of running jobs and their event queues
jobs_lock = threading.Lock()  # Lock to synchronize access to the running_jobs list
server_start_time = datetime.now()
HMAC_SECRET = os.environ.get("HMAC_SECRET", "change-me-to-use-altcha")
HMAC_KEY_SECRET = os.environ.get("HMAC_KEY_SECRET", "change-me-to-use-altcha")

use_altcha = HMAC_SECRET != "change-me-to-use-altcha" and HMAC_KEY_SECRET != "change-me-to-use-altcha"
# use_altcha = False
usedSignatures = None
signatureLock = threading.Lock()  # Lock to synchronize access to the usedSignatures cache
if use_altcha:
    # Keep track of used challenge signatures to prevent replay attacks.
    usedSignatures = TTLCache(maxsize=10000, ttl=300)  # up to 10,000 items; expire after 5 min

def new_challenge() -> Challenge:
    return create_challenge(
        algorithm="PBKDF2/SHA-256",
        cost=5000,
        counter=secrets.randbelow(8000),
        hmac_secret=HMAC_SECRET,
        hmac_key_secret=HMAC_KEY_SECRET,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=5)
    )

def create_event_queue() -> queue.Queue:
    return queue.Queue(maxsize=500)

def enqueue_event(event_queue: queue.Queue, event: dict) -> None:
    try:
        event_queue.put_nowait(event)
    except queue.Full:
        # Terminal events must not be dropped or an SSE stream can remain alive forever.
        if event.get("type") in {"complete", "critical"}:
            try:
                event_queue.get_nowait()
                event_queue.put_nowait(event)
            except (queue.Empty, queue.Full):
                pass

def release_job_memory(sync_context) -> None:
    """Drop large job-owned objects and return free arenas to libc when supported."""
    sync_context.trakt_data = None
    sync_context.pmdb_headers = None
    sync_context.event_queue = None
    sync_context.trakt_profile = None
    gc.collect()
    try:
        ctypes.CDLL(None).malloc_trim(0)
    except (AttributeError, OSError):
        pass

def get_running_job(job_id: str) -> dict | None:
    global running_jobs

    with jobs_lock:
        job = next((job for job in running_jobs if job["job_id"] == job_id), None)
    return job

def remove_job(job_id: str) -> None:
    global running_jobs

    with jobs_lock:
        running_jobs = [job for job in running_jobs if job["job_id"] != job_id]

def add_job(job_id: str, event_queue: queue.Queue, pmdb_api_key: str) -> None:
    global running_jobs

    with jobs_lock:
        running_jobs.append({"job_id": job_id, "event_queue": event_queue, "pmdb_api_key": pmdb_api_key})

def check_signature(signature: str) -> bool:
    global usedSignatures

    if signature is None or len(signature) != 64:
        return True  # Treat None as already used to prevent bypassing the check

    with signatureLock:
        return usedSignatures.get(signature, False)

def claim_signature(signature: str) -> bool:
    with signatureLock:
        if usedSignatures.get(signature, False):
            return False
        usedSignatures[signature] = True
        return True
    
def search_running_jobs(pmdb_api_key: str) -> list:
    global running_jobs

    jobs = []
    with jobs_lock:
        jobs = [job for job in running_jobs if job["pmdb_api_key"] == pmdb_api_key]
    return jobs

class sync_options(BaseModel):
    sync_lists_choice: bool = False
    sync_movie_resume_points_choice: bool = False
    sync_movie_watch_history_choice: bool = False
    sync_show_resume_points_choice: bool = False
    sync_dropped_shows_choice: bool = False
    sync_show_watch_history_choice: bool = False
    sync_watchlist_choice: bool = False
    trakt_data: dict

    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "sync_lists_choice": True,
                    "sync_movie_resume_points_choice": True,
                    "sync_movie_watch_history_choice": False,
                    "sync_show_resume_points_choice": True,
                    "sync_dropped_shows_choice": False,
                    "sync_show_watch_history_choice": True,
                    "sync_watchlist_choice": False,
                    "trakt_data": {
                        "watched-history": [],
                        "lists-watchlist": [],
                        "lists-lists": [],
                        "watched-playback": [],
                        "user-profile": [],
                        "hidden-calendar": []
                    }
                }
            ]
        }
    }

class server_status(BaseModel):
    status: str
    version: str
    altcha_enabled: bool
    server_time: str
    server_uptime_seconds: float

    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "status": "ok",
                    "version": "1.0.0",
                    "altcha_enabled": True,
                    "server_time": "2026-04-13T13:19:44.808877",
                    "server_uptime_seconds": 272.221156,
                }
            ]
        }
    }

class altcha_parameters(BaseModel):
    algorithm: str
    cost: int
    keyLength: int
    keyPrefix: str
    nonce: str
    salt: str
    keySignature: str
    expiresAt: int

    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "algorithm": "PBKDF2/SHA-512",
                    "cost": 5000,
                    "keyLength": 32,
                    "keyPrefix": "013d5c6dddaffcddd08f0289115e4696",
                    "nonce": "2e9401da78961a6cc8ed155f21150a6b",
                    "salt": "eca92ad3b401037513a4d4be6543b753",
                    "keySignature": "f5ad9803ea9379092c7aa1a41b8a2f8e8dad932ecea0e27dbb4638b0e478c25b",
                    "expiresAt": 1791494153
                }
            ]
        }
    }

class altcha_challange(BaseModel):
    parameters: altcha_parameters
    signature: str

    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "parameters": {
                        "algorithm": "PBKDF2/SHA-512",
                        "cost": 5000,
                        "keyLength": 32,
                        "keyPrefix": "013d5c6dddaffcddd08f0289115e4696",
                        "nonce": "2e9401da78961a6cc8ed155f21150a6b",
                        "salt": "eca92ad3b401037513a4d4be6543b753",
                        "keySignature": "f5ad9803ea9379092c7aa1a41b8a2f8e8dad932ecea0e27dbb4638b0e478c25b",
                        "expiresAt": 1791494153
                    },
                    "signature": "61ec0543a1a406a952362d3059bab55b2ed7a4ae6177a570e803e4484222d3f8"
                }
            ]
        }
    }

def decode_cookie(cookie_value: str) -> dict | None:
    try:
        encryption_key = os.getenv("cookie_encryption_key")

        decoded = base64.b64decode(cookie_value).decode()
        decrypted = Fernet(encryption_key).decrypt(decoded.encode()).decode()
        return json.loads(base64.urlsafe_b64decode(decrypted).decode())
    except Exception as e:
        print(f"Error decoding cookie: {e}")
        return None
    
def encode_cookie(data: dict) -> str | None:
    try:
        encryption_key = os.getenv("cookie_encryption_key")

        encoded = base64.urlsafe_b64encode(json.dumps(data).encode()).decode()
        encrypted = Fernet(encryption_key).encrypt(encoded.encode()).decode()
        return base64.b64encode(encrypted.encode()).decode()
    except Exception as e:
        print(f"Error encoding cookie: {e}")
        return None

@app.get("/status")
def get_server_status() -> server_status:
    global trakt_api_url, userAgent

    returnDict = {
        "status": "ok",
        "version": version,
        "altcha_enabled": use_altcha,
        "server_time": datetime.now().isoformat(),
        "server_uptime_seconds": (datetime.now() - server_start_time).total_seconds()
    }

    status_return = server_status(**returnDict)

    return status_return
    
@app.post("/pmdb/auth")
def authenticate_pmdb_user(response: Response, Authorization: str = Header(default=None)) -> dict:
    if not Authorization:
        raise HTTPException(status_code=401, detail="Missing Authorization header")
    
    api_key = Authorization.split(" ")[-1]  # Extract the API key from the header
    if not api_key:
        raise HTTPException(status_code=401, detail="Missing API key")
    
    success = check_pmdb_token(api_key)
    if not success:
        raise HTTPException(status_code=401, detail="Invalid PMDB API key")

    pmdb_auth = {
        "api_key": api_key
    }
    cookie = encode_cookie(pmdb_auth)

    response.set_cookie(key="pmdb_auth", value=cookie, httponly=True, max_age=30*24*3600, samesite="strict", secure=False if os.getenv("domain", "http://127.0.0.1:8000").startswith("http://") else True)  # Set PMDB auth cookie for 30 days
    return {"success": True, "message": "PMDB authentication successful"}

@app.get("/auth/status")
def get_authentication_status(response: Response, pmdb_auth: str | None = Cookie(default=None)) -> dict:

    pmdb_logged_in = pmdb_auth is not None

    # Decode the auth cookies from base64
    if pmdb_auth:
        pmdb_auth = decode_cookie(pmdb_auth)
        if not pmdb_auth:
            print("Failed to decode pmdb_auth cookie")
            pmdb_logged_in = False
        else:
            pmdb_auth = pmdb_auth.get("api_key", "")

    if pmdb_logged_in:
        pmdb_logged_in = check_pmdb_token(pmdb_auth)

    pmdb_user = None

    if pmdb_logged_in and pmdb_auth:
        pmdb_user = pmdb_auth[:15] + "..."  # Show only the first 15 characters of the PMDB API key for privacy
    else:
        response.delete_cookie(key="pmdb_auth")

    return {
        "pmdb": pmdb_logged_in,
        "pmdb_user": pmdb_user
    }

def migrate_data(sync_context: dict, sync_options: dict, event_queue: queue.Queue, job_id: str) -> None:
    try:
        if sync_options.get("sync_watchlist_choice"):
            sync_watchlist(sync_context)
        sync_context.trakt_data.pop("lists-watchlist", None)
        enqueue_event(event_queue, {"type": "progress", "message": "Finished syncing watchlist", "step": 1, "progress": 14})

        if sync_options.get("sync_lists_choice"):
            sync_lists(sync_context)
        sync_context.trakt_data.pop("lists-lists", None)
        enqueue_event(event_queue, {"type": "progress", "message": "Finished syncing lists", "step": 2, "progress": 29})

        if sync_options.get("sync_show_watch_history_choice"):
            sync_show_watch_history(sync_context)
        enqueue_event(event_queue, {"type": "progress", "message": "Finished syncing show watch history", "step": 3, "progress": 43})

        if sync_options.get("sync_movie_watch_history_choice"):
            sync_movie_watch_history(sync_context)
        sync_context.trakt_data.pop("watched-history", None)
        enqueue_event(event_queue, {"type": "progress", "message": "Finished syncing movie watch history", "step": 4, "progress": 57})

        if sync_options.get("sync_dropped_shows_choice"):
            sync_dropped_shows(sync_context)
        sync_context.trakt_data.pop("hidden-calendar", None)
        enqueue_event(event_queue, {"type": "progress", "message": "Finished syncing dropped shows", "step": 5, "progress": 71})

        if sync_options.get("sync_show_resume_points_choice"):
            sync_resume_points(sync_context, "episodes")
        enqueue_event(event_queue, {"type": "progress", "message": "Finished syncing show resume points", "step": 6, "progress": 86})
            
        if sync_options.get("sync_movie_resume_points_choice"):
            sync_resume_points(sync_context, "movies")
        sync_context.trakt_data.pop("watched-playback", None)

        enqueue_event(event_queue, {"type": "complete", "message": "Migration complete", "step": 7, "progress": 100})
    except Exception as e:
        print(f"Error during migration: {e}")
        traceback.print_exc()
        enqueue_event(event_queue, {"type": "critical", "message": f"Migration failed: {str(e)}"})
    finally:
        remove_job(job_id)
        release_job_memory(sync_context)

def create_sync_job(sync_context: dict, sync_options: dict, event_queue: queue.Queue) -> tuple[str, queue.Queue, threading.Thread]:
    job_id = f"job_{uuid4()}_{int(datetime.now().timestamp())}"  # Create a unique job ID based on the current timestamp and number of running jobs
    thread = threading.Thread(target=migrate_data, args=(sync_context, sync_options, event_queue, job_id))
    return job_id, event_queue, thread

# Used for testing the event streaming without running the actual migration logic
def create_sync_job_dummy() -> tuple[str, queue.Queue, threading.Thread]:
    job_id = f"job_{uuid4()}_{int(datetime.now().timestamp())}"  # Create a unique job ID based on the current timestamp and number of running jobs
    print(f"Created dummy job with ID:\n{job_id}\nJob URL:\n/migrate/{job_id}/events")
    event_queue = create_event_queue()
    add_job(job_id, event_queue, os.getenv("PMDB_API_KEY"))  # Add the new job to the list of running jobs with a dummy PMDB API key

    def dummy_event_generator() -> None:
        for i in range(6):
            enqueue_event(event_queue, {"type": "progress", "message": f"Dummy progress update {i+1}/6", "step": i+1, "progress": round((i+1)/6 * 100, 0), "complete": True if i == 5 else False})
            sleep(15)  # Simulate time taken for each step of the migration
        enqueue_event(event_queue, {"type": "complete", "message": "Dummy migration complete"})
        remove_job(job_id)  # Remove the job from the running jobs list after completion

    # Create a thread that simulates sending events to the queue
    thread = threading.Thread(target=dummy_event_generator)
    thread.start()
    return job_id, event_queue, thread

@app.post("/migrate")
def request_data_migration(sync_options: sync_options, response: Response, altcha: str | None = Header(default=None), pmdb_auth: str | None = Cookie(default=None)) -> dict:
    if shutdown_requested.is_set():
        raise HTTPException(status_code=503, detail="Server is shutting down; new migrations are disabled")

    if use_altcha:
        # Verify the Altcha challenge solution provided in the request
        if not altcha:
            raise HTTPException(status_code=400, detail="Altcha challenge solution is required")

        decoded_payload = None
        try:
            decoded_payload = json.loads(base64.b64decode(altcha).decode())
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid altcha payload")

        #print(f"Received Altcha payload: {decoded_payload}")

        sig = decoded_payload.get("challenge", {}).get("signature", None)
        if check_signature(sig):
            raise HTTPException(status_code=400, detail="Duplicate altcha challenge signature") from None

        if "solution" in decoded_payload:
            try:
                payload = Payload.from_dict(decoded_payload)
                result = verify_solution(
                    payload,
                    HMAC_SECRET,
                    hmac_key_secret=HMAC_KEY_SECRET,
                )
            except (TypeError, ValueError, KeyError):
                raise HTTPException(status_code=400, detail="Invalid altcha payload")

            #print(f"ALTCHA server signature verification result: {result.__dict__}")
            if not result.verified:
                reason = (
                    "expired"
                    if result.expired
                    else "invalid signature"
                    if result.invalid_signature
                    else "invalid solution"
                )
                raise HTTPException(status_code=400, detail=f"ALTCHA verification failed: {reason}")

            # Mark the signature as used while also checking for duplicates to prevent replay attacks
            if not claim_signature(sig):
                raise HTTPException(
                    status_code=400,
                    detail="Duplicate altcha challenge signature",
                )

            #return {"altcha": result.__dict__}
        else:
            raise HTTPException(status_code=400, detail="Invalid altcha payload structure")

    if not pmdb_auth:
        raise HTTPException(status_code=401, detail="Not authenticated with PMDB")

    trakt_auth = sync_options.trakt_data.get("user-profile", None)
    if not trakt_auth:
        raise HTTPException(status_code=401, detail="Not authenticated with Trakt or missing Trakt user profile data")
    
    pmdb_auth = decode_cookie(pmdb_auth)
    pmdb_api_key = pmdb_auth.get("api_key", "") if pmdb_auth else None
    if not pmdb_api_key:
        print("Failed to decode pmdb_auth cookie")
        raise HTTPException(status_code=400, detail="Invalid PMDB authentication cookie")

    existing_jobs = search_running_jobs(pmdb_api_key)
    if existing_jobs:
        response.status_code = status.HTTP_409_CONFLICT
        return {"success": True, "job_id": existing_jobs[0].get("job_id"), "events_url": f"/migrate/{existing_jobs[0].get('job_id')}/events", "message": "A migration job is already running for this PMDB account. Please wait for it to complete before starting a new one."}
    
    try:
        event_queue = create_event_queue()  # Create a bounded event queue for this job
        sync_context = build_sync_context(pmdb_api_key, event_queue, sync_options.trakt_data)  # Build the sync context with the provided options and event queue

        # Do not duplicate the potentially huge export into the worker's options.
        sync_options_data = sync_options.model_dump(exclude={"trakt_data"})
        job_id, event_queue, thread = create_sync_job(sync_context, sync_options_data, event_queue)  # Create the sync job and get the event queue
        add_job(job_id, event_queue, pmdb_api_key)  # Add the new job to the list of running jobs

        thread.start()

        return {"success": True, "job_id": job_id, "events_url": f"/migrate/{job_id}/events", "message": "Migration job started successfully"}
    except Exception as e:
        print(f"Error starting migration job: {e}")
        traceback.print_exc()
        raise HTTPException(status_code=500, detail="Failed to start migration job")

def stream_sync_job(job_id: str, pmdb_api_key: str, request: Request) -> StreamingResponse:
    job = get_running_job(job_id)
    if job:
        if job["pmdb_api_key"] != pmdb_api_key:
            raise HTTPException(status_code=403, detail="Forbidden: You do not have access to this job's events")
    else:
        raise HTTPException(status_code=404, detail="Job not found")

    event_queue = job["event_queue"]

    async def event_generator() -> any:
        last_event_time = datetime.now()
        while True:
            if await request.is_disconnected():
                break
            try:
                event = await asyncio.to_thread(event_queue.get, True, 1)  # Wait for an event with a timeout to allow checking for disconnects
                last_event_time = datetime.now()
                yield f"data: {json.dumps(event)}\n\n"
                event_type = event.get("type")
                if event_type in ["complete", "critical"]:
                    break  # Stop streaming after terminal events
            except queue.Empty:
                if (datetime.now() - last_event_time).total_seconds() > 15:  # Send a keep-alive comment every 30 seconds if no events have been sent
                    yield ": keep-alive\n\n"
                    last_event_time = datetime.now()

    return StreamingResponse(event_generator(), media_type="text/event-stream")

@app.get("/migrate/{job_id}/events")
def migrate_job_events(job_id: str, request: Request, pmdb_auth: str | None = Cookie(default=None)) -> StreamingResponse:
    pmdb_api_key = None

    if pmdb_auth:
        pmdb_auth = decode_cookie(pmdb_auth) if pmdb_auth else None
        pmdb_api_key = pmdb_auth.get("api_key", "") if pmdb_auth else None
        if not pmdb_api_key:
            raise HTTPException(status_code=400, detail="Invalid PMDB authentication cookie")
    else:
        raise HTTPException(status_code=401, detail="Not authenticated with PMDB")
    
    return stream_sync_job(job_id, pmdb_api_key, request)

@app.get("/challenge")
def get_challenge() -> altcha_challange:
    if not use_altcha:
        raise HTTPException(status_code=503, detail="Altcha is not enabled on this server")

    challenge = new_challenge()
    data = challenge.to_dict()
    return data

# This mounts the "static" directory to serve static files (like the callback HTML page) at the root URL.
# `html=True` makes `/` resolve to `static/index.html` automatically.
app.mount("/", StaticFiles(directory="static", html=True), name="static")

#create_sync_job_dummy()  # Create a dummy job on startup to test the event streaming without running the actual migration logic