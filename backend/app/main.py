import json
from pathlib import Path
from uuid import uuid4

from fastapi import FastAPI, Depends, HTTPException, UploadFile, File, BackgroundTasks, Form
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from starlette.background import BackgroundTask
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy.orm import Session
from PIL import Image
import httpx
import subprocess

from app.core import settings
from app.db import Base, engine, get_db
from app.models import User, UploadedImage, Video, VideoScene, GenerationJob, VideoFile
from app.security import hash_password, verify_password, token, current_user, admin_user
from app.worker import process, EFFECTS, TRANSITIONS

Base.metadata.create_all(bind=engine)


def recover_interrupted_jobs():
    """A restart/crash kills running renders; mark them failed instead of 'processing' forever."""
    from app.db import SessionLocal
    message = "Server restarted while this video was being created. Please generate it again."
    db = SessionLocal()
    try:
        for video in db.query(Video).filter(Video.status.in_(["pending", "processing"])).all():
            video.status, video.error = "failed", message
        for job in db.query(GenerationJob).filter(GenerationJob.status.in_(["pending", "processing"])).all():
            job.status, job.error = "failed", message
        db.commit()
    except Exception:
        db.rollback()
    finally:
        db.close()


recover_interrupted_jobs()


def ensure_admin():
    """Create (or re-enable) the first admin from ADMIN_EMAIL / ADMIN_PASSWORD.
    The password is only set when the account is first created, so changing it
    later from the admin panel is never overwritten by a restart."""
    import logging
    from app.db import SessionLocal
    email = (settings.admin_email or "").strip().lower()
    db = SessionLocal()
    try:
        if not email or not settings.admin_password:
            if not db.query(User).filter_by(is_admin=True).first():
                logging.getLogger("space_consultant").warning(
                    "No admin account exists. Set ADMIN_EMAIL and ADMIN_PASSWORD to create one.")
            return
        user = db.query(User).filter_by(email=email).first()
        if not user:
            db.add(User(email=email, full_name=settings.admin_name, hashed_password=hash_password(settings.admin_password), is_admin=True, is_active=True))
        else:
            user.is_admin, user.is_active = True, True
        db.commit()
    except Exception:
        db.rollback()
        logging.getLogger("space_consultant").exception("Could not create the admin account")
    finally:
        db.close()


ensure_admin()
app = FastAPI(title=settings.app_name, version="1.1.0")
# CORS: include both common local frontend origins explicitly.
# Keep configured origins for deployments, and normalize trailing slashes.
_configured_origins = getattr(settings, "cors_list", []) or []
if isinstance(_configured_origins, str):
    _configured_origins = [
        item.strip() for item in _configured_origins.split(",") if item.strip()
    ]

_allowed_origins = {
    "http://localhost:5173",
    "http://127.0.0.1:5173",
}
for _origin in _configured_origins:
    if isinstance(_origin, str) and _origin.strip():
        _allowed_origins.add(_origin.strip().rstrip("/"))

app.add_middleware(
    CORSMiddleware,
    allow_origins=sorted(_allowed_origins),
    # Allow localhost/127.0.0.1 dev origins on any port (e.g. Vite preview).
    allow_origin_regex=r"https?://(localhost|127\.0\.0\.1)(:\d+)?",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(Exception)
async def unhandled_error(request, exc):
    """Unhandled errors skip CORSMiddleware, which makes the browser show a misleading
    'CORS error'. Send the CORS headers ourselves so the real 500 is visible."""
    import logging
    logging.getLogger("space_consultant").exception("Unhandled error on %s", request.url.path)
    origin = request.headers.get("origin", "")
    headers = {}
    if origin and origin.rstrip("/") in _allowed_origins:
        headers = {"Access-Control-Allow-Origin": origin, "Access-Control-Allow-Credentials": "true", "Vary": "Origin"}
    return JSONResponse({"detail": "Internal server error"}, status_code=500, headers=headers)


class Login(BaseModel):
    email: EmailStr
    password: str


class NewUser(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)
    full_name: str = Field(default="", max_length=160)
    is_admin: bool = False


class UserUpdate(BaseModel):
    full_name: str | None = Field(default=None, max_length=160)
    password: str | None = Field(default=None, min_length=8, max_length=128)
    is_active: bool | None = None
    is_admin: bool | None = None


class Generate(BaseModel):
    mode: str
    image_id: int
    prompt: str = ""
    script: str = ""
    voiceover_text: str = ""
    voice_id: str = "en-IN-NeerjaNeural"
    effect: str = "zoom_in"
    duration: int = Field(default=5, ge=5, le=60)
    resolution: str = "720p"
    aspect_ratio: str = "9:16"


class Script(BaseModel):
    topic: str
    language: str = "English"
    tone: str = "professional"
    duration: int = 30


class Preview(BaseModel):
    text: str = Field(min_length=1, max_length=3000)
    voice_id: str = "en-IN-NeerjaNeural"


VOICE_CATALOG = [
    {"id": "en-IN-NeerjaNeural", "name": "Neerja", "language": "English (India)", "gender": "Female"},
    {"id": "en-IN-PrabhatNeural", "name": "Prabhat", "language": "English (India)", "gender": "Male"},
    {"id": "hi-IN-SwaraNeural", "name": "Swara", "language": "Hindi (India)", "gender": "Female"},
    {"id": "hi-IN-MadhurNeural", "name": "Madhur", "language": "Hindi (India)", "gender": "Male"},
    {"id": "en-US-AriaNeural", "name": "Aria", "language": "English (US)", "gender": "Female"},
    {"id": "en-US-GuyNeural", "name": "Guy", "language": "English (US)", "gender": "Male"},
    {"id": "en-GB-SoniaNeural", "name": "Sonia", "language": "English (UK)", "gender": "Female"},
    {"id": "en-GB-RyanNeural", "name": "Ryan", "language": "English (UK)", "gender": "Male"},
]


def save_upload(file: UploadFile, data: bytes, user_id: int, db: Session):
    extensions = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}
    if file.content_type not in extensions:
        raise HTTPException(415, f"{file.filename}: only JPG, PNG and WEBP are supported")
    if not data or len(data) > settings.max_upload_mb * 1024 * 1024:
        raise HTTPException(413, f"{file.filename}: image exceeds {settings.max_upload_mb} MB limit")
    path = Path(settings.upload_dir) / (uuid4().hex + extensions[file.content_type])
    path.write_bytes(data)
    try:
        with Image.open(path) as image:
            image.verify()
    except Exception:
        path.unlink(missing_ok=True)
        raise HTTPException(400, f"{file.filename}: invalid image file")
    item = UploadedImage(user_id=user_id, filename=file.filename or path.name, path=str(path), content_type=file.content_type)
    db.add(item)
    db.flush()
    return item


# When the React build is copied to backend/static (single-host deploy), serve it from here too.
STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


@app.get("/")
def root():
    if (STATIC_DIR / "index.html").exists():
        return FileResponse(STATIC_DIR / "index.html")
    return {"name": settings.app_name, "status": "online", "docs": "/docs"}


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/api/auth/login")
def login(x: Login, db: Session = Depends(get_db)):
    user = db.query(User).filter_by(email=x.email.lower()).first()
    if not user or not verify_password(x.password, user.hashed_password):
        raise HTTPException(401, "Incorrect email or password")
    if not user.is_active:
        raise HTTPException(403, "Account deactivated")
    return {"access_token": token(user.id), "user": {"id": user.id, "email": user.email, "full_name": user.full_name, "is_admin": user.is_admin}}


@app.get("/api/auth/me")
def me(user=Depends(current_user)):
    return {"id": user.id, "email": user.email, "full_name": user.full_name, "is_admin": user.is_admin}


@app.post("/api/images/upload")
async def upload(file: UploadFile = File(...), user=Depends(current_user), db: Session = Depends(get_db)):
    data = await file.read()
    item = save_upload(file, data, user.id, db)
    db.commit()
    return {"id": item.id, "filename": item.filename}


def stored_ids(db: Session, video_ids):
    """Ids of videos whose MP4 is saved in the database (does not load the video bytes)."""
    if not video_ids:
        return set()
    return {row[0] for row in db.query(VideoFile.video_id).filter(VideoFile.video_id.in_(list(video_ids))).all()}


def file_available(video: Video, stored: set):
    return bool(video.output_path and Path(video.output_path).exists()) or video.id in stored


def serial(video: Video, db: Session | None = None, stored: set | None = None):
    if stored is None:
        stored = stored_ids(db, [video.id]) if db is not None else set()
    available = video.status == "completed" and file_available(video, stored)
    result = {
        "id": video.id,
        "title": video.title,
        "mode": video.mode,
        "status": video.status,
        "prompt": video.prompt,
        "duration": video.duration,
        "resolution": video.resolution,
        "aspect_ratio": video.aspect_ratio,
        "error": video.error,
        "created_at": video.created_at.isoformat(),
        "download_url": f"/api/videos/{video.id}/download" if available else None,
        "file_expired": video.status == "completed" and not available,
    }
    if db is not None:
        scenes = db.query(VideoScene).filter_by(video_id=video.id).order_by(VideoScene.position).all()
        result["scenes"] = [{"position": s.position, "image_id": s.image_id, "prompt": s.prompt, "duration": s.duration} for s in scenes]
        result["scene_count"] = len(scenes)
        job = db.query(GenerationJob).filter_by(video_id=video.id).first()
        result["stage"] = job.provider if job and video.status in ("pending", "processing") else ""
    return result


def create_job(x: Generate, user, db: Session, background_tasks: BackgroundTasks):
    if x.mode not in ("image_to_video", "talking_avatar", "marketing"):
        raise HTTPException(400, "Unsupported generation mode")
    if x.resolution not in ("720p", "1080p") or x.aspect_ratio not in ("9:16", "1:1", "16:9"):
        raise HTTPException(400, "Unsupported output settings")
    image = db.query(UploadedImage).filter_by(id=x.image_id, user_id=user.id).first()
    if not image:
        raise HTTPException(404, "Image not found")
    narration = (x.voiceover_text or x.script).strip()
    if x.mode != "marketing" and not x.prompt and not narration:
        raise HTTPException(400, "Add a prompt or script")
    if len(narration) > 10000:
        raise HTTPException(400, "Voiceover text cannot exceed 10,000 characters")
    if narration and x.voice_id not in {v["id"] for v in VOICE_CATALOG}:
        raise HTTPException(400, "Select a supported AI voice")
    # Same JSON format as the multi-image endpoint, so the worker reads the chosen voice.
    if x.effect not in EFFECTS:
        raise HTTPException(400, "Unsupported motion effect")
    script_config = json.dumps({"voiceover_text": narration, "voice_id": x.voice_id, "effect": x.effect})
    video = Video(user_id=user.id, image_id=image.id, title=x.prompt[:80] or x.mode, mode=x.mode, prompt=x.prompt, script=script_config, image_path=image.path, duration=x.duration, resolution=x.resolution, aspect_ratio=x.aspect_ratio)
    db.add(video)
    db.commit()
    db.refresh(video)
    db.add(GenerationJob(video_id=video.id))
    db.commit()
    background_tasks.add_task(process, video.id)
    return serial(video, db)


@app.post("/api/videos/generate")
def generate(x: Generate, background_tasks: BackgroundTasks, user=Depends(current_user), db: Session = Depends(get_db)):
    return create_job(x, user, db, background_tasks)


@app.post("/api/videos/talking-avatar")
def talking(x: Generate, background_tasks: BackgroundTasks, user=Depends(current_user), db: Session = Depends(get_db)):
    if x.mode != "talking_avatar":
        raise HTTPException(400, "mode must be talking_avatar")
    return create_job(x, user, db, background_tasks)


@app.post("/api/videos/multi-image")
async def create_multi_image_video(
    background_tasks: BackgroundTasks,
    files: list[UploadFile] = File(...),
    scenes: str = Form(...),
    generation_method: str = Form("slideshow"),
    resolution: str = Form("720p"),
    aspect_ratio: str = Form("9:16"),
    title: str = Form("Multi-image video"),
    voiceover_text: str = Form(""),
    voice_id: str = Form("en-IN-NeerjaNeural"),
    transition: str = Form("fade"),
    transition_seconds: float = Form(0.8),
    user=Depends(current_user),
    db: Session = Depends(get_db),
):
    if not 2 <= len(files) <= 20:
        raise HTTPException(400, "Upload between 2 and 20 images")
    if generation_method not in ("slideshow", "ai_motion"):
        raise HTTPException(400, "generation_method must be slideshow or ai_motion")
    if resolution not in ("720p", "1080p") or aspect_ratio not in ("9:16", "1:1", "16:9"):
        raise HTTPException(400, "Unsupported output settings")
    if voiceover_text.strip() and voice_id not in {v["id"] for v in VOICE_CATALOG}:
        raise HTTPException(400, "Select a supported AI voice")
    if transition not in TRANSITIONS:
        raise HTTPException(400, "Unsupported transition")
    if not 0.2 <= transition_seconds <= 1.5:
        raise HTTPException(400, "Transition length must be between 0.2 and 1.5 seconds")
    if len(voiceover_text) > 10000:
        raise HTTPException(400, "Voiceover text cannot exceed 10,000 characters")
    try:
        scene_data = json.loads(scenes)
    except json.JSONDecodeError:
        raise HTTPException(400, "Scene settings must be valid JSON")
    if not isinstance(scene_data, list) or len(scene_data) != len(files):
        raise HTTPException(400, "Provide one scene setting for each image")

    validated = []
    total_duration = 0
    for index, scene in enumerate(scene_data):
        try:
            duration = int(scene.get("duration", 5))
        except (TypeError, ValueError):
            raise HTTPException(400, f"Scene {index + 1}: duration must be a number")
        if not 2 <= duration <= 60:
            raise HTTPException(400, f"Scene {index + 1}: duration must be between 2 and 60 seconds")
        prompt = str(scene.get("prompt", ""))[:2000]
        effect = str(scene.get("effect", "auto"))
        if effect not in EFFECTS:
            raise HTTPException(400, f"Scene {index + 1}: unsupported motion effect")
        total_duration += duration
        validated.append({"duration": duration, "prompt": prompt, "effect": effect})
    if total_duration > 300:
        raise HTTPException(400, "Total video duration cannot exceed 300 seconds")

    uploaded = []
    try:
        for file in files:
            uploaded.append(save_upload(file, await file.read(), user.id, db))
        first = uploaded[0]
        mode = "multi_image_ai" if generation_method == "ai_motion" else "multi_image_slideshow"
        video = Video(
            user_id=user.id,
            image_id=first.id,
            title=(title or "Multi-image video")[:255],
            mode=mode,
            prompt=f"{len(uploaded)} scenes · {generation_method}",
            script=json.dumps({
                "voiceover_text": voiceover_text.strip(),
                "voice_id": voice_id,
                "effects": [scene["effect"] for scene in validated],
                "transition": transition,
                "transition_seconds": transition_seconds,
            }),
            image_path=first.path,
            duration=total_duration,
            resolution=resolution,
            aspect_ratio=aspect_ratio,
        )
        db.add(video)
        db.flush()
        for position, (image, scene) in enumerate(zip(uploaded, validated)):
            db.add(VideoScene(video_id=video.id, image_id=image.id, image_path=image.path, position=position, prompt=scene["prompt"], duration=scene["duration"]))
        db.add(GenerationJob(video_id=video.id))
        db.commit()
        db.refresh(video)
    except Exception:
        db.rollback()
        for image in uploaded:
            Path(image.path).unlink(missing_ok=True)
        raise

    background_tasks.add_task(process, video.id)
    return serial(video, db)


VIDEO_TYPES = {"video/mp4": ".mp4", "video/quicktime": ".mov", "video/webm": ".webm", "video/x-matroska": ".mkv", "video/x-m4v": ".m4v"}


@app.post("/api/videos/add-voice")
async def add_voice(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    voiceover_text: str = Form(...),
    voice_id: str = Form("en-IN-NeerjaNeural"),
    audio_mode: str = Form("replace"),
    title: str = Form("Video with AI voice"),
    user=Depends(current_user),
    db: Session = Depends(get_db),
):
    from starlette.concurrency import run_in_threadpool
    from app.worker import media_duration, MAX_VOICE_VIDEO_SECONDS

    text = voiceover_text.strip()
    if not text:
        raise HTTPException(400, "Write the narration text for the AI voice")
    if len(text) > 10000:
        raise HTTPException(400, "Voiceover text cannot exceed 10,000 characters")
    if voice_id not in {v["id"] for v in VOICE_CATALOG}:
        raise HTTPException(400, "Select a supported AI voice")
    if audio_mode not in ("replace", "mix"):
        raise HTTPException(400, "audio_mode must be replace or mix")
    suffix = VIDEO_TYPES.get(file.content_type or "") or Path(file.filename or "").suffix.lower()
    if suffix not in set(VIDEO_TYPES.values()):
        raise HTTPException(415, "Upload an MP4, MOV, WEBM or MKV video")

    path = Path(settings.upload_dir) / (uuid4().hex + suffix)
    limit = settings.max_video_upload_mb * 1024 * 1024
    size = 0
    try:
        with path.open("wb") as out:
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                if size > limit:
                    raise HTTPException(413, f"Video exceeds {settings.max_video_upload_mb} MB limit")
                out.write(chunk)
        if size == 0:
            raise HTTPException(400, "Empty video file")
        try:
            seconds = await run_in_threadpool(media_duration, path)
        except Exception:
            raise HTTPException(400, "This file is not a readable video")
        if seconds > MAX_VOICE_VIDEO_SECONDS:
            raise HTTPException(400, f"Video is {seconds:.0f}s long. Maximum is {MAX_VOICE_VIDEO_SECONDS} seconds.")
    except Exception:
        path.unlink(missing_ok=True)
        raise

    item = UploadedImage(user_id=user.id, filename=file.filename or path.name, path=str(path), content_type=file.content_type or "video/mp4")
    db.add(item)
    db.flush()
    video = Video(
        user_id=user.id, image_id=item.id, title=(title or "Video with AI voice")[:255], mode="video_voice",
        prompt=f"Uploaded video + AI voice ({audio_mode})",
        script=json.dumps({"voiceover_text": text, "voice_id": voice_id, "audio_mode": audio_mode, "original_volume": 0.25}),
        image_path=str(path), duration=max(1, round(seconds)), resolution="source", aspect_ratio="source",
    )
    db.add(video)
    db.commit()
    db.refresh(video)
    db.add(GenerationJob(video_id=video.id))
    db.commit()
    background_tasks.add_task(process, video.id)
    return serial(video, db)


@app.get("/api/videos/history")
def history(user=Depends(current_user), db: Session = Depends(get_db)):
    videos = db.query(Video).filter_by(user_id=user.id).order_by(Video.created_at.desc()).limit(100).all()
    stored = stored_ids(db, [v.id for v in videos])
    return [serial(video, db, stored) for video in videos]


@app.get("/api/videos/{vid}")
def get_video(vid: int, user=Depends(current_user), db: Session = Depends(get_db)):
    video = db.query(Video).filter_by(id=vid, user_id=user.id).first()
    if not video:
        raise HTTPException(404, "Video not found")
    return serial(video, db)


@app.get("/api/videos/{vid}/download")
def download(vid: int, user=Depends(current_user), db: Session = Depends(get_db)):
    video = db.query(Video).filter_by(id=vid, user_id=user.id).first()
    if not video:
        raise HTTPException(404, "Video not found")
    if video.output_path and Path(video.output_path).exists():
        return FileResponse(video.output_path, media_type="video/mp4", filename=f"space-consultant-{vid}.mp4")
    stored = db.query(VideoFile).filter_by(video_id=vid).first()
    if not stored:
        raise HTTPException(404, "This video file expired when the server restarted. Please generate it again.")
    return Response(
        stored.data, media_type="video/mp4",
        headers={"Content-Disposition": f'attachment; filename="space-consultant-{vid}.mp4"'},
    )


@app.delete("/api/videos/{vid}")
def delete_video(vid: int, user=Depends(current_user), db: Session = Depends(get_db)):
    video = db.query(Video).filter_by(id=vid, user_id=user.id).first()
    if not video:
        raise HTTPException(404, "Video not found")
    scenes = db.query(VideoScene).filter_by(video_id=vid).all()
    paths = {video.output_path, *(scene.image_path for scene in scenes)}
    for path in paths:
        if path:
            Path(path).unlink(missing_ok=True)
    db.query(VideoScene).filter_by(video_id=vid).delete()
    db.query(VideoFile).filter_by(video_id=vid).delete()
    db.query(GenerationJob).filter_by(video_id=vid).delete()
    db.delete(video)
    db.commit()
    return {"message": "deleted"}


@app.get("/api/voices")
def voices(user=Depends(current_user)):
    return [{**voice, "available": True, "provider": "Microsoft Edge TTS"} for voice in VOICE_CATALOG]


@app.post("/api/voices/preview")
async def voice_preview(x: Preview, user=Depends(current_user)):
    if x.voice_id not in {v["id"] for v in VOICE_CATALOG}:
        raise HTTPException(400, "Unsupported voice selection")
    out = str(Path(settings.output_dir) / (uuid4().hex + ".mp3"))
    try:
        from starlette.concurrency import run_in_threadpool
        from app.worker import synthesize_speech
        await run_in_threadpool(synthesize_speech, x.text, x.voice_id, out, 1)
        if not Path(out).exists() or Path(out).stat().st_size == 0:
            raise RuntimeError("Voice provider returned an empty audio file")
    except Exception as exc:
        Path(out).unlink(missing_ok=True)
        raise HTTPException(503, f"AI voice preview failed: {exc}")
    return FileResponse(
        out, media_type="audio/mpeg", filename="voice-preview.mp3",
        background=BackgroundTask(lambda: Path(out).unlink(missing_ok=True)),
    )


@app.post("/api/scripts/generate")
async def make_script(x: Script, user=Depends(current_user)):
    if not settings.llm_base_url or not settings.llm_model:
        raise HTTPException(503, "Configure LLM_BASE_URL and LLM_MODEL")
    headers = {"Content-Type": "application/json"}
    if settings.llm_api_key:
        headers["Authorization"] = "Bearer " + settings.llm_api_key
    payload = {"model": settings.llm_model, "messages": [{"role": "system", "content": "Write concise natural voiceover scripts; do not invent facts."}, {"role": "user", "content": f"Write a {x.duration}-second {x.tone} video script in {x.language} about {x.topic}. Spoken words only."}]}
    try:
        async with httpx.AsyncClient(timeout=90) as client:
            response = await client.post(settings.llm_base_url.rstrip("/") + "/chat/completions", headers=headers, json=payload)
            response.raise_for_status()
            return {"script": response.json()["choices"][0]["message"]["content"].strip()}
    except Exception as exc:
        raise HTTPException(503, str(exc))


@app.get("/api/admin/dashboard")
def admin_dashboard(admin=Depends(admin_user), db: Session = Depends(get_db)):
    return {"users": db.query(User).count(), "videos": db.query(Video).count(), "completed": db.query(Video).filter_by(status="completed").count(), "failed": db.query(Video).filter_by(status="failed").count()}


def user_out(u: User, video_count: int = 0):
    return {"id": u.id, "email": u.email, "full_name": u.full_name, "is_admin": u.is_admin,
            "is_active": u.is_active, "created_at": u.created_at.isoformat() if u.created_at else None,
            "video_count": video_count}


@app.get("/api/admin/users")
def admin_list_users(admin=Depends(admin_user), db: Session = Depends(get_db)):
    from sqlalchemy import func
    counts = dict(db.query(Video.user_id, func.count(Video.id)).group_by(Video.user_id).all())
    return [user_out(u, counts.get(u.id, 0)) for u in db.query(User).order_by(User.id.desc()).all()]


@app.post("/api/admin/users", status_code=201)
def admin_create_user(x: NewUser, admin=Depends(admin_user), db: Session = Depends(get_db)):
    email = x.email.lower()
    if db.query(User).filter_by(email=email).first():
        raise HTTPException(409, "A user with this email already exists")
    user = User(email=email, full_name=x.full_name.strip(), hashed_password=hash_password(x.password), is_admin=x.is_admin, is_active=True)
    db.add(user)
    db.commit()
    db.refresh(user)
    return user_out(user)


@app.patch("/api/admin/users/{uid}")
def admin_update_user(uid: int, x: UserUpdate, admin=Depends(admin_user), db: Session = Depends(get_db)):
    user = db.get(User, uid)
    if not user:
        raise HTTPException(404, "User not found")
    if user.id == admin.id and (x.is_active is False or x.is_admin is False):
        raise HTTPException(400, "You cannot deactivate or demote your own account")
    if x.full_name is not None:
        user.full_name = x.full_name.strip()
    if x.password:
        user.hashed_password = hash_password(x.password)
    if x.is_active is not None:
        user.is_active = x.is_active
    if x.is_admin is not None:
        user.is_admin = x.is_admin
    db.commit()
    db.refresh(user)
    return user_out(user)


@app.delete("/api/admin/users/{uid}")
def admin_delete_user(uid: int, admin=Depends(admin_user), db: Session = Depends(get_db)):
    user = db.get(User, uid)
    if not user:
        raise HTTPException(404, "User not found")
    if user.id == admin.id:
        raise HTTPException(400, "You cannot delete your own account")
    video_ids = [v.id for v in db.query(Video).filter_by(user_id=uid).all()]
    paths = [v.output_path for v in db.query(Video).filter_by(user_id=uid).all() if v.output_path]
    paths += [i.path for i in db.query(UploadedImage).filter_by(user_id=uid).all() if i.path]
    if video_ids:
        db.query(VideoFile).filter(VideoFile.video_id.in_(video_ids)).delete(synchronize_session=False)
        db.query(VideoScene).filter(VideoScene.video_id.in_(video_ids)).delete(synchronize_session=False)
        db.query(GenerationJob).filter(GenerationJob.video_id.in_(video_ids)).delete(synchronize_session=False)
        db.query(Video).filter(Video.id.in_(video_ids)).delete(synchronize_session=False)
    db.query(UploadedImage).filter_by(user_id=uid).delete(synchronize_session=False)
    db.delete(user)
    db.commit()
    for p in paths:
        try:
            Path(p).unlink(missing_ok=True)
        except Exception:
            pass
    return {"ok": True}


@app.get("/api/admin/providers")
def admin_providers(admin=Depends(admin_user)):
    return [
        {"name": "Replicate image-to-video", "configured": bool(settings.replicate_api_token and settings.replicate_image_video_version)},
        {"name": "Edge TTS voices", "configured": True},
        {"name": "FFmpeg slideshow export", "configured": bool(settings.ffmpeg_bin)},
    ]


if (STATIC_DIR / "index.html").exists():
    from fastapi.staticfiles import StaticFiles

    if (STATIC_DIR / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=STATIC_DIR / "assets"), name="assets")

    @app.get("/{full_path:path}", include_in_schema=False)
    def frontend_page(full_path: str):
        """Any non-API address returns the React app so page refresh and deep links work."""
        if full_path.startswith("api/"):
            raise HTTPException(404, "Not found")
        candidate = (STATIC_DIR / full_path).resolve()
        if full_path and candidate.is_file() and STATIC_DIR.resolve() in candidate.parents:
            return FileResponse(candidate)
        return FileResponse(STATIC_DIR / "index.html")
