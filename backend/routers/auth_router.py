from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session
from datetime import datetime
from pydantic import BaseModel
from models.database import get_db, User
from typing import Optional
from auth import (
    verify_password, create_access_token, require_user, require_admin, hash_password,
    client_ip, check_login_rate_limit, record_login_failure, record_login_success
)

router = APIRouter()


class LoginRequest(BaseModel):
    username: str
    password: str


@router.post("/login")
def login(req: LoginRequest, request: Request, db: Session = Depends(get_db)):
    ip = client_ip(request)
    check_login_rate_limit(ip)

    user = db.query(User).filter(User.username == req.username).first()
    if not user or not verify_password(req.password, user.password_hash):
        record_login_failure(ip)
        raise HTTPException(401, "Invalid username or password.")

    record_login_success(ip)
    user.last_login = datetime.utcnow()
    db.commit()

    token = create_access_token(user.id, user.username)
    return {"access_token": token, "token_type": "bearer", "username": user.username, "role": user.role or "user"}


@router.get("/me")
def me(current_user: dict = Depends(require_user)):
    return current_user


# ── Users (admin only) ─────────────────────────────────────────────────────
ROLES = ("admin", "user")


class UserCreate(BaseModel):
    username: str
    password: str
    role: str = "user"


class UserUpdate(BaseModel):
    role: Optional[str] = None
    password: Optional[str] = None


def _out(u: User) -> dict:
    return {"id": u.id, "username": u.username, "role": u.role or "user",
            "created_at": u.created_at.isoformat() if u.created_at else None,
            "last_login": u.last_login.isoformat() if u.last_login else None}


def _check_password(p: str):
    if len(p or "") < 8:
        raise HTTPException(400, "Password must be at least 8 characters.")


def _admins_left(db: Session, without_id: int) -> int:
    return db.query(User).filter(User.role == "admin", User.id != without_id).count()


@router.get("/users")
def list_users(db: Session = Depends(get_db), _: dict = Depends(require_admin)):
    return [_out(u) for u in db.query(User).order_by(User.username).all()]


@router.post("/users")
def create_user(req: UserCreate, db: Session = Depends(get_db), _: dict = Depends(require_admin)):
    name = req.username.strip()
    if not name:
        raise HTTPException(400, "Enter a username.")
    if req.role not in ROLES:
        raise HTTPException(400, "Role must be admin or user.")
    _check_password(req.password)
    if db.query(User).filter(User.username == name).first():
        raise HTTPException(400, f"A user named '{name}' already exists.")
    u = User(username=name, password_hash=hash_password(req.password), role=req.role)
    db.add(u)
    db.commit()
    db.refresh(u)
    return _out(u)


@router.put("/users/{user_id}")
def update_user(user_id: int, req: UserUpdate, db: Session = Depends(get_db), me: dict = Depends(require_admin)):
    u = db.query(User).filter(User.id == user_id).first()
    if not u:
        raise HTTPException(404, "User not found.")
    if req.role is not None:
        if req.role not in ROLES:
            raise HTTPException(400, "Role must be admin or user.")
        if req.role != "admin" and (u.role == "admin") and _admins_left(db, u.id) == 0:
            raise HTTPException(400, "There must always be at least one admin.")
        u.role = req.role
    if req.password:
        _check_password(req.password)
        u.password_hash = hash_password(req.password)
    db.commit()
    return _out(u)


@router.delete("/users/{user_id}")
def delete_user(user_id: int, db: Session = Depends(get_db), me: dict = Depends(require_admin)):
    u = db.query(User).filter(User.id == user_id).first()
    if not u:
        raise HTTPException(404, "User not found.")
    if u.id == me["user_id"]:
        raise HTTPException(400, "You can't remove your own account.")
    if u.role == "admin" and _admins_left(db, u.id) == 0:
        raise HTTPException(400, "There must always be at least one admin.")
    db.delete(u)
    db.commit()
    return {"deleted": user_id}
