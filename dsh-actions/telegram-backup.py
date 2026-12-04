#!/usr/bin/env python3
"""Best-effort offsite backup of dsh state snapshots to Telegram (MTProto).

Secrets are read from the environment only:
  TELEGRAM_API_ID, TELEGRAM_API_HASH, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID

Modes:
  probe       list chats the bot can post to (helps find TELEGRAM_CHAT_ID)
  chat-id     read recent updates through the Bot API to find the channel id
  resolve     resolve a private invite hash to a chat id (best effort)
  send-test   send a text message and an optional small file
  upload      upload snapshot parts + a manifest, then apply retention
  fetch       download the latest (or a named) backup and verify checksums

The script never prints secrets. Upload failures exit non-zero; the caller is
expected to treat them as warnings and keep the state save.
"""

import argparse
import asyncio
import hashlib
import json
import logging
import os
import sys
import tempfile
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

MAX_FILE_BYTES = 2_000_000_000
CHUNK = 4 * 1024 * 1024
PART_SIZE = 512 * 1024


def log(message):
    stamp = datetime.now(timezone.utc).strftime("%H:%M:%S")
    print(f"[telegram {stamp}] {message}", file=sys.stderr, flush=True)


def fail(code, message):
    log(f"ERROR: {message}")
    sys.exit(code)


def env(name, required=True):
    value = os.environ.get(name, "").strip()
    if required and not value:
        fail(3, f"missing required environment variable: {name}")
    return value


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_json(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError:
        return default
    except Exception as exc:
        fail(4, f"cannot read JSON {path}: {exc}")


def write_json_atomic(path, value):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, target)


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            block = handle.read(CHUNK)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def chat_value():
    raw = env("TELEGRAM_CHAT_ID")
    if raw.startswith("@"):
        return raw
    try:
        return int(raw)
    except ValueError:
        fail(3, "TELEGRAM_CHAT_ID must be a numeric id or @username")


def format_chat_id(entity):
    name = type(entity).__name__
    if name == "Channel":
        return f"-100{entity.id}"
    if name == "Chat":
        return f"-{entity.id}"
    return str(entity.id)


def all_bot_tokens():
    tokens = []
    primary = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if primary:
        tokens.append(primary)
    raw = os.environ.get("TELEGRAM_BOT_TOKENS", "")
    for item in raw.replace(";", ",").replace("\n", ",").split(","):
        item = item.strip()
        if item and item not in tokens:
            tokens.append(item)
    if not tokens:
        fail(3, "missing required environment variable: TELEGRAM_BOT_TOKEN")
    return tokens


def make_client(bot_token=None):
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    try:
        api_id = int(env("TELEGRAM_API_ID"))
    except ValueError:
        fail(3, "TELEGRAM_API_ID must be numeric")
    api_hash = env("TELEGRAM_API_HASH")
    if bot_token is None:
        bot_token = env("TELEGRAM_BOT_TOKEN")
    client = TelegramClient(
        StringSession(),
        api_id,
        api_hash,
        connection_retries=4,
        request_retries=4,
        timeout=60,
    )
    return client, bot_token


async def connect(client, bot_token):
    try:
        await client.start(bot_token=bot_token)
        me = await client.get_me()
    except Exception as exc:
        fail(2, f"cannot connect to Telegram: {type(exc).__name__}: {exc}")
    log(f"connected as @{getattr(me, 'username', None) or me.id}")
    return me


async def resolve_entity(client):
    value = chat_value()
    try:
        return await client.get_entity(value)
    except Exception as exc:
        fail(
            2,
            f"cannot resolve TELEGRAM_CHAT_ID {value!r}: {type(exc).__name__}: {exc}",
        )


def progress_callback(name):
    state = {"next": 25}

    def callback(current, total):
        if total <= 0:
            return
        percent = int(current * 100 / total)
        if percent >= state["next"]:
            log(f"{name}: {percent}% ({current}/{total} bytes)")
            while state["next"] <= percent:
                state["next"] += 25

    return callback


async def send_file(client, entity, path, caption, name):
    from telethon.errors import FloodWaitError

    for attempt in range(2):
        try:
            return await client.send_file(
                entity,
                str(path),
                caption=caption,
                force_document=True,
                progress_callback=progress_callback(name),
            )
        except FloodWaitError as exc:
            if attempt == 0 and exc.seconds <= 120:
                log(f"flood wait {exc.seconds}s before retrying {name}")
                await asyncio.sleep(exc.seconds + 2)
                continue
            raise


async def upload_file_parallel(client, entity, path, caption, name, workers):
    path = Path(path)
    size = path.stat().st_size
    if workers <= 1 or size <= 10 * 1024 * 1024:
        return await send_file(client, entity, path, caption, name)

    from telethon import TelegramClient
    from telethon.errors import FloodWaitError
    from telethon.helpers import generate_random_long
    from telethon.sessions import StringSession
    from telethon.tl import types
    from telethon.tl.functions.upload import SaveBigFilePartRequest

    total_parts = (size + PART_SIZE - 1) // PART_SIZE
    file_id = generate_random_long()
    api_id = int(env("TELEGRAM_API_ID"))
    api_hash = env("TELEGRAM_API_HASH")
    session_str = client.session.save()

    worker_clients = [client]
    try:
        for _ in range(max(0, workers - 1)):
            worker = TelegramClient(
                StringSession(session_str),
                api_id,
                api_hash,
                connection_retries=4,
                request_retries=4,
                timeout=60,
            )
            await worker.connect()
            if not await worker.is_user_authorized():
                await worker.disconnect()
                fail(2, "parallel upload worker session is not authorized")
            worker_clients.append(worker)

        queue = asyncio.Queue()
        for index in range(total_parts):
            queue.put_nowait(index)
        errors = []
        done = 0
        report_step = max(1, total_parts // 10)
        fd = os.open(str(path), os.O_RDONLY)
        try:

            async def worker_loop(worker):
                nonlocal done
                while not errors:
                    try:
                        index = queue.get_nowait()
                    except asyncio.QueueEmpty:
                        return
                    data = os.pread(fd, PART_SIZE, index * PART_SIZE)
                    if not data:
                        errors.append(RuntimeError(f"empty part {index}"))
                        return
                    for attempt in range(4):
                        try:
                            await worker(
                                SaveBigFilePartRequest(
                                    file_id, index, total_parts, data
                                )
                            )
                            break
                        except FloodWaitError as exc:
                            if exc.seconds > 120:
                                errors.append(exc)
                                return
                            await asyncio.sleep(exc.seconds + 1)
                        except Exception as exc:
                            if attempt == 3:
                                errors.append(exc)
                                return
                            await asyncio.sleep(1 + attempt)
                    done += 1
                    if done == total_parts or done % report_step == 0:
                        log(f"{name}: {done}/{total_parts} parts")

            await asyncio.gather(*(worker_loop(c) for c in worker_clients))
        finally:
            os.close(fd)
        if errors:
            raise errors[0]
        input_file = types.InputFileBig(file_id, total_parts, name)
        return await client.send_file(
            entity, input_file, caption=caption, force_document=True
        )
    finally:
        for worker in worker_clients[1:]:
            try:
                await worker.disconnect()
            except Exception:
                pass


async def download_file_parallel(client, message, path, workers):
    path = Path(path)
    size = message.document.size if message.document else message.file.size
    if workers <= 1 or size <= 10 * 1024 * 1024:
        await client.download_media(message, file=str(path))
        return size

    from telethon import TelegramClient, utils
    from telethon.errors import FloodWaitError
    from telethon.sessions import StringSession

    info = utils.get_input_location(message.media)
    dc_id, location = info
    if dc_id is None:
        dc_id = message.document.dc_id if message.document else None
    api_id = int(env("TELEGRAM_API_ID"))
    api_hash = env("TELEGRAM_API_HASH")
    session_str = client.session.save()
    name = path.name

    worker_clients = [client]
    try:
        for _ in range(max(0, workers - 1)):
            worker = TelegramClient(
                StringSession(session_str),
                api_id,
                api_hash,
                connection_retries=4,
                request_retries=4,
                timeout=60,
            )
            await worker.connect()
            if not await worker.is_user_authorized():
                await worker.disconnect()
                fail(2, "parallel download worker session is not authorized")
            worker_clients.append(worker)

        total_parts = (size + PART_SIZE - 1) // PART_SIZE
        with open(path, "wb") as handle:
            handle.truncate(size)
        queue = asyncio.Queue()
        for index in range(total_parts):
            queue.put_nowait(index)
        errors = []
        done = 0
        report_step = max(1, total_parts // 10)

        async def worker_loop(worker):
            nonlocal done
            fd = os.open(str(path), os.O_WRONLY)
            try:
                while not errors:
                    try:
                        index = queue.get_nowait()
                    except asyncio.QueueEmpty:
                        return
                    start = index * PART_SIZE
                    want = min(PART_SIZE, size - start)
                    chunks = (want + PART_SIZE - 1) // PART_SIZE
                    for attempt in range(4):
                        got = 0
                        try:
                            async for chunk in worker.iter_download(
                                location,
                                offset=start,
                                limit=chunks,
                                request_size=PART_SIZE,
                                file_size=size,
                                dc_id=dc_id,
                            ):
                                if not chunk:
                                    break
                                piece = chunk[: want - got]
                                os.pwrite(fd, piece, start + got)
                                got += len(piece)
                                if got >= want:
                                    break
                            if got >= want:
                                break
                            raise IOError(
                                f"short read at part {index}: {got}/{want} bytes"
                            )
                        except FloodWaitError as exc:
                            if exc.seconds > 120:
                                errors.append(exc)
                                return
                            await asyncio.sleep(exc.seconds + 1)
                        except Exception as exc:
                            if attempt == 3:
                                errors.append(exc)
                                return
                            await asyncio.sleep(1 + attempt)
                    done += 1
                    if done == total_parts or done % report_step == 0:
                        log(f"{name}: {done}/{total_parts} parts")
            finally:
                os.close(fd)

        await asyncio.gather(*(worker_loop(c) for c in worker_clients))
        if errors:
            raise errors[0]
        return size
    finally:
        for worker in worker_clients[1:]:
            try:
                await worker.disconnect()
            except Exception:
                pass


def build_manifest(snapshot, sid, files):
    return {
        "version": 1,
        "kind": "dsh-state-telegram-backup",
        "snapshot_id": sid,
        "uploaded_at": now_iso(),
        "snapshot": snapshot,
        "files": files,
    }


def dry_run_upload(args):
    snapshot = load_json(args.snapshot)
    sid = snapshot.get("id") if isinstance(snapshot, dict) else None
    if not sid:
        fail(4, f"snapshot file has no id: {args.snapshot}")
    if not args.part:
        fail(4, "upload requires at least one --part")
    seen = set()
    total = 0
    for item in args.part:
        path = Path(item)
        if not path.is_file():
            fail(4, f"part not found: {path}")
        if path.name in seen:
            fail(4, f"duplicate part name: {path.name}")
        seen.add(path.name)
        size = path.stat().st_size
        if size <= 0:
            fail(4, f"empty part: {path.name}")
        if size > MAX_FILE_BYTES:
            fail(4, f"part exceeds Telegram limit: {path.name} ({size} bytes)")
        total += size
        log(f"dry-run: would upload {path.name} ({size} bytes)")
    state = load_json(args.state, {"version": 1, "backups": []})
    backups = state.get("backups", []) if isinstance(state, dict) else []
    if any(b.get("snapshot_id") == sid for b in backups):
        log(f"dry-run: snapshot {sid} is already backed up; would skip")
        return
    log(
        f"dry-run: snapshot {sid}, {len(args.part)} parts, {total} bytes; "
        f"keep={args.keep}"
    )
    for old in backups[args.keep :]:
        log(f"dry-run: would delete old backup {old.get('snapshot_id')}")


async def cmd_upload(args):
    if args.dry_run:
        dry_run_upload(args)
        return 0

    snapshot = load_json(args.snapshot)
    sid = snapshot.get("id") if isinstance(snapshot, dict) else None
    if not sid:
        fail(4, f"snapshot file has no id: {args.snapshot}")
    if not args.part:
        fail(4, "upload requires at least one --part")

    state = load_json(args.state, {"version": 1, "backups": []})
    if not isinstance(state, dict):
        state = {"version": 1, "backups": []}
    backups = state.get("backups", [])
    if not isinstance(backups, list):
        backups = []
    if any(b.get("snapshot_id") == sid for b in backups):
        log(f"snapshot {sid} is already backed up; nothing to do")
        return 0

    files = []
    total = 0
    seen = set()
    for item in args.part:
        path = Path(item)
        if not path.is_file():
            fail(4, f"part not found: {path}")
        if path.name in seen:
            fail(4, f"duplicate part name: {path.name}")
        seen.add(path.name)
        size = path.stat().st_size
        if size <= 0:
            fail(4, f"empty part: {path.name}")
        if size > MAX_FILE_BYTES:
            fail(4, f"part exceeds Telegram limit: {path.name} ({size} bytes)")
        files.append(
            {
                "name": path.name,
                "path": str(path),
                "bytes": size,
                "sha256": sha256_file(path),
            }
        )
        total += size

    tokens = all_bot_tokens()
    clients = []
    entities = []
    sent_by_bot = {}
    try:
        for token in tokens:
            client, _ = make_client(token)
            await connect(client, token)
            entities.append(await resolve_entity(client))
            clients.append(client)
        entity = entities[0]
        chat = format_chat_id(entity)
        log(
            f"uploading snapshot {sid}: {len(files)} parts, {total} bytes "
            f"to {chat} ({getattr(entity, 'title', None) or chat}) "
            f"with {len(clients)} bot(s)"
        )

        count = len(files)
        for index, item in enumerate(files):
            item["bot"] = index % len(clients)
        sent_by_bot = {index: [] for index in range(len(clients))}

        async def upload_group(bot_index):
            for item in files:
                if item["bot"] != bot_index:
                    continue
                position = files.index(item) + 1
                caption = f"dsh-state {sid} {position}/{count}"
                message = await upload_file_parallel(
                    clients[bot_index],
                    entities[bot_index],
                    item["path"],
                    caption,
                    item["name"],
                    args.workers,
                )
                sent_by_bot[bot_index].append(message.id)
                item["message_id"] = message.id
                log(
                    f"sent {item['name']} as message {message.id} "
                    f"via bot {bot_index}"
                )

        await asyncio.gather(*(upload_group(i) for i in range(len(clients))))
        for item in files:
            del item["path"]

        manifest = build_manifest(snapshot, sid, files)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            suffix=".json",
            prefix="dsh-telegram-",
            delete=False,
        ) as handle:
            json.dump(manifest, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            manifest_path = handle.name
        try:
            manifest_name = f"dsh-telegram-{sid}.json"
            from telethon.tl.types import DocumentAttributeFilename

            message = await clients[0].send_file(
                entity,
                manifest_path,
                caption=f"dsh-state {sid} manifest",
                force_document=True,
                attributes=[DocumentAttributeFilename(manifest_name)],
            )
            manifest_message_id = message.id
            sent_by_bot[0].append(message.id)
            log(f"sent manifest as message {message.id}")
        finally:
            try:
                os.unlink(manifest_path)
            except OSError:
                pass

        entry = {
            "snapshot_id": sid,
            "uploaded_at": now_iso(),
            "chat_id": chat,
            "manifest_message_id": manifest_message_id,
            "manifest_bot": 0,
            "files": files,
        }
        backups = [b for b in backups if b.get("snapshot_id") != sid]
        backups.insert(0, entry)
        state["version"] = 1
        state["updated_at"] = entry["uploaded_at"]
        state["chat_id"] = chat
        state["backups"] = backups

        removed = []
        for old in backups[args.keep :]:
            groups = {}
            if old.get("manifest_message_id"):
                groups.setdefault(old.get("manifest_bot", 0), []).append(
                    old["manifest_message_id"]
                )
            for item in old.get("files", []):
                if item.get("message_id"):
                    groups.setdefault(item.get("bot", 0), []).append(
                        item["message_id"]
                    )
            if not groups:
                removed.append(old.get("snapshot_id"))
                continue
            try:
                for bot_index, ids in groups.items():
                    if bot_index >= len(clients):
                        bot_index = 0
                    await clients[bot_index].delete_messages(
                        entities[bot_index], ids
                    )
                removed.append(old.get("snapshot_id"))
                log(f"deleted old backup {old.get('snapshot_id')}")
            except Exception as exc:
                log(
                    f"WARN: cannot delete old backup {old.get('snapshot_id')}: "
                    f"{type(exc).__name__}: {exc}"
                )
        if removed:
            state["backups"] = [
                b for b in state["backups"] if b.get("snapshot_id") not in removed
            ]

        write_json_atomic(args.state, state)
        print(
            json.dumps(
                {
                    "ok": True,
                    "snapshot": sid,
                    "chat_id": chat,
                    "messages": sum(len(ids) for ids in sent_by_bot.values()),
                    "deleted": len(removed),
                    "bytes": total,
                }
            )
        )
        return 0
    except SystemExit:
        raise
    except Exception as exc:
        log(f"upload failed: {type(exc).__name__}: {exc}")
        if os.environ.get("DSH_DEBUG_LOG_TAIL") == "true":
            traceback.print_exc()
        for bot_index, ids in sent_by_bot.items():
            if not ids:
                continue
            try:
                await clients[bot_index].delete_messages(entities[bot_index], ids)
                log(f"cleaned up {len(ids)} partially sent messages")
            except Exception as cleanup_exc:
                log(
                    f"WARN: cannot clean up partial messages: "
                    f"{type(cleanup_exc).__name__}: {cleanup_exc}"
                )
        return 2
    finally:
        for client in clients:
            try:
                await client.disconnect()
            except Exception:
                pass


async def cmd_bots(_args):
    tokens = all_bot_tokens()
    failures = 0
    for index, token in enumerate(tokens):
        client, _ = make_client(token)
        try:
            await client.start(bot_token=token)
            me = await client.get_me()
            entity = await client.get_entity(chat_value())
            chat = format_chat_id(entity)
            message = await client.send_message(
                entity,
                f"dsh bot check {index}: @{getattr(me, 'username', None)}",
            )
            await client.delete_messages(entity, [message.id])
            log(
                f"bot[{index}] ok @{getattr(me, 'username', None)} "
                f"id={me.id} chat={chat} post=ok"
            )
        except Exception as exc:
            failures += 1
            log(f"bot[{index}] FAILED {type(exc).__name__}: {exc}")
        finally:
            try:
                await client.disconnect()
            except Exception:
                pass
    return 1 if failures else 0


async def cmd_diag(_args):
    client, bot_token = make_client()
    try:
        await connect(client, bot_token)
        session = client.session
        log(f"dc_id={session.dc_id} server={session.server_address}:{session.port}")
        me = await client.get_me()
        log(f"bot_id={me.id} username=@{getattr(me, 'username', None)}")
        return 0
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass


async def cmd_probe(_args):
    client, bot_token = make_client()
    try:
        await connect(client, bot_token)
        try:
            dialogs = await client.get_dialogs(limit=100)
        except Exception as exc:
            log(
                "cannot list dialogs with a bot account "
                f"({type(exc).__name__}); add the bot to the channel as an "
                "admin and send a message there, then read the chat id from a "
                "message link (https://t.me/c/<id>/<msg>)"
            )
            return 0
        if not dialogs:
            log(
                "no dialogs found; add the bot to the channel as an admin, "
                "then post a message in the channel"
            )
            return 0
        for dialog in dialogs:
            entity = dialog.entity
            log(
                f"{format_chat_id(entity)}\t{type(entity).__name__}\t"
                f"{dialog.name}\t@{dialog.username}"
                if dialog.username
                else f"{format_chat_id(entity)}\t{type(entity).__name__}\t{dialog.name}"
            )
        return 0
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass


async def cmd_resolve(args):
    from telethon.tl.functions.messages import CheckChatInviteRequest

    invite = args.invite.lstrip("+")
    if invite.startswith("https://t.me/"):
        invite = invite.rsplit("/", 1)[-1].lstrip("+")
    client, bot_token = make_client()
    try:
        await connect(client, bot_token)
        result = await client(CheckChatInviteRequest(invite))
        chat = getattr(result, "chat", None)
        log(f"result type: {type(result).__name__}")
        if chat is not None:
            log(f"chat id: {format_chat_id(chat)}")
            log(f"title: {getattr(chat, 'title', None)}")
        else:
            log(f"title: {getattr(result, 'title', None)}")
            log("the bot is not a member yet; add it to the channel as admin")
        return 0
    except Exception as exc:
        log(f"resolve failed: {type(exc).__name__}: {exc}")
        return 2
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass


async def cmd_chat_id(_args):
    import urllib.error
    import urllib.request

    token = env("TELEGRAM_BOT_TOKEN")
    url = f"https://api.telegram.org/bot{token}/getUpdates?limit=100&timeout=0"
    try:
        with urllib.request.urlopen(url, timeout=30) as response:
            data = json.load(response)
    except urllib.error.HTTPError as exc:
        fail(2, f"Telegram Bot API HTTP {exc.code}")
    except Exception as exc:
        fail(2, f"Telegram Bot API request failed: {type(exc).__name__}")
    if not data.get("ok"):
        fail(2, "Telegram Bot API returned an error")
    seen = set()
    for update in data.get("result", []):
        for key in (
            "channel_post",
            "message",
            "edited_channel_post",
            "edited_message",
            "my_chat_member",
            "chat_member",
        ):
            payload = update.get(key)
            chat = payload.get("chat") if isinstance(payload, dict) else None
            if not chat or chat.get("id") in seen:
                continue
            seen.add(chat["id"])
            title = chat.get("title") or chat.get("username") or chat.get("first_name")
            print(f"{chat['id']}\t{chat.get('type')}\t{title}")
    if not seen:
        log(
            "no updates found; add the bot to the channel as an admin, post a "
            "message there, then retry"
        )
    return 0


async def cmd_send_test(args):
    client, bot_token = make_client()
    try:
        await connect(client, bot_token)
        entity = await resolve_entity(client)
        chat = format_chat_id(entity)
        text = f"dsh-web telegram backup test {now_iso()}"
        message = await client.send_message(entity, text)
        log(f"sent test text as message {message.id} to {chat}")
        if args.file:
            path = Path(args.file)
            if not path.is_file():
                fail(4, f"test file not found: {path}")
            msg = await send_file(
                client, entity, path, "dsh-web telegram test file", path.name
            )
            log(f"sent test file as message {msg.id}")
        return 0
    except SystemExit:
        raise
    except Exception as exc:
        log(f"send-test failed: {type(exc).__name__}: {exc}")
        return 2
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass


async def cmd_speed(args):
    if args.files < 1 or args.files > 8:
        fail(3, "--files must be between 1 and 8")
    if args.size_mb < 10 or args.size_mb > 1000:
        fail(3, "--size-mb must be between 10 and 1000")
    if args.workers < 1 or args.workers > 32:
        fail(3, "--workers must be between 1 and 32")
    client, bot_token = make_client()
    sent_ids = []
    workdir = tempfile.mkdtemp(prefix="dsh-speed-")
    try:
        await connect(client, bot_token)
        entity = await resolve_entity(client)
        total_bytes = 0
        paths = []
        for index in range(args.files):
            path = Path(workdir) / f"dsh-speed-{index:02d}.bin"
            with open(path, "wb") as handle:
                handle.truncate(args.size_mb * 1024 * 1024)
            paths.append(path)
            total_bytes += path.stat().st_size
        started = time.monotonic()
        messages = []
        for index, path in enumerate(paths, start=1):
            message = await upload_file_parallel(
                client,
                entity,
                path,
                f"dsh speed test {index}/{args.files}",
                path.name,
                args.workers,
            )
            messages.append(message)
            sent_ids.append(message.id)
        elapsed = time.monotonic() - started
        mib = total_bytes / (1024 * 1024)
        rate = mib / elapsed if elapsed > 0 else 0
        log(
            f"upload speed: {mib:.1f} MiB in {elapsed:.1f}s = "
            f"{rate:.2f} MiB/s with {args.workers} workers"
        )

        started = time.monotonic()
        for index, (message, path) in enumerate(zip(messages, paths), start=1):
            target = Path(workdir) / f"{path.name}.down"
            got = await download_file_parallel(
                client, message, target, args.workers
            )
            if got != path.stat().st_size or target.stat().st_size != got:
                raise IOError(f"downloaded size mismatch for {path.name}")
        elapsed = time.monotonic() - started
        rate = mib / elapsed if elapsed > 0 else 0
        log(
            f"download speed: {mib:.1f} MiB in {elapsed:.1f}s = "
            f"{rate:.2f} MiB/s with {args.workers} workers"
        )
        if sent_ids:
            await client.delete_messages(entity, sent_ids)
            log(f"deleted {len(sent_ids)} speed test message(s)")
        return 0
    except SystemExit:
        raise
    except Exception as exc:
        log(f"speed test failed: {type(exc).__name__}: {exc}")
        return 2
    finally:
        import shutil

        shutil.rmtree(workdir, ignore_errors=True)
        try:
            await client.disconnect()
        except Exception:
            pass


async def cmd_multispeed(args):
    if args.size_mb < 10 or args.size_mb > 1000:
        fail(3, "--size-mb must be between 10 and 1000")
    if args.workers < 1 or args.workers > 32:
        fail(3, "--workers must be between 1 and 32")
    tokens = all_bot_tokens()
    workdir = tempfile.mkdtemp(prefix="dsh-multispeed-")
    clients = []
    entities = []
    paths = []
    messages = []
    try:
        for index, token in enumerate(tokens):
            client, _ = make_client(token)
            await client.start(bot_token=token)
            me = await client.get_me()
            entity = await client.get_entity(chat_value())
            path = Path(workdir) / f"dsh-multi-{index:02d}.bin"
            with open(path, "wb") as handle:
                handle.truncate(args.size_mb * 1024 * 1024)
            clients.append(client)
            entities.append(entity)
            paths.append(path)
            log(
                f"bot[{index}] @{getattr(me, 'username', None)} "
                f"ready for {path.name}"
            )

        total_bytes = sum(path.stat().st_size for path in paths)
        mib = total_bytes / (1024 * 1024)

        async def upload_one(index):
            message = await upload_file_parallel(
                clients[index],
                entities[index],
                paths[index],
                f"dsh multi speed {index + 1}/{len(paths)}",
                paths[index].name,
                args.workers,
            )
            messages.append((index, message))

        started = time.monotonic()
        await asyncio.gather(*(upload_one(i) for i in range(len(paths))))
        elapsed = time.monotonic() - started
        log(
            f"multi upload: {mib:.1f} MiB in {elapsed:.1f}s = "
            f"{mib / elapsed:.2f} MiB/s with {len(paths)} bots x "
            f"{args.workers} workers"
        )

        async def download_one(index):
            message = next(m for i, m in messages if i == index)
            target = Path(workdir) / f"{paths[index].name}.down"
            await download_file_parallel(
                clients[index], message, target, args.workers
            )

        started = time.monotonic()
        await asyncio.gather(*(download_one(i) for i in range(len(paths))))
        elapsed = time.monotonic() - started
        log(
            f"multi download: {mib:.1f} MiB in {elapsed:.1f}s = "
            f"{mib / elapsed:.2f} MiB/s with {len(paths)} bots x "
            f"{args.workers} workers"
        )
        return 0
    except SystemExit:
        raise
    except Exception as exc:
        log(f"multi speed test failed: {type(exc).__name__}: {exc}")
        return 2
    finally:
        import shutil

        for index, client in enumerate(clients):
            ids = [m.id for i, m in messages if i == index]
            if ids:
                try:
                    await client.delete_messages(entities[index], ids)
                except Exception:
                    pass
            try:
                await client.disconnect()
            except Exception:
                pass
        shutil.rmtree(workdir, ignore_errors=True)


async def cmd_fetch(args):
    state = load_json(args.state)
    if not isinstance(state, dict) or not state.get("backups"):
        fail(4, f"no backups recorded in {args.state}")
    backups = state["backups"]
    entry = None
    if args.snapshot in (None, "", "latest"):
        entry = backups[0]
    else:
        for candidate in backups:
            if candidate.get("snapshot_id") == args.snapshot:
                entry = candidate
                break
    if entry is None:
        fail(4, f"snapshot not found in state: {args.snapshot}")

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    tokens = all_bot_tokens()
    clients = []
    entities = []
    try:
        for token in tokens:
            client, _ = make_client(token)
            await connect(client, token)
            entities.append(await resolve_entity(client))
            clients.append(client)
        groups = {}
        for item in entry.get("files", []):
            name = item.get("name")
            message_id = item.get("message_id")
            if not name or not message_id:
                fail(4, "backup entry is missing file name or message id")
            if args.name and name not in args.name:
                continue
            bot_index = item.get("bot", 0)
            if bot_index >= len(clients):
                bot_index = 0
            groups.setdefault(bot_index, []).append(item)
        if not groups:
            fail(4, "no matching files in backup entry")

        async def fetch_group(bot_index):
            for item in groups[bot_index]:
                name = item["name"]
                message_id = item["message_id"]
                message = await clients[bot_index].get_messages(
                    entities[bot_index], ids=message_id
                )
                if message is None:
                    fail(4, f"message {message_id} not found for {name}")
                path = out / name
                await download_file_parallel(
                    clients[bot_index], message, path, args.workers
                )
                size = path.stat().st_size
                digest = sha256_file(path)
                if size != item.get("bytes"):
                    fail(
                        4,
                        f"size mismatch for {name}: {size} != {item.get('bytes')}",
                    )
                if digest != item.get("sha256"):
                    fail(4, f"sha256 mismatch for {name}")
                log(f"fetched {name} ({size} bytes, sha256 ok)")

        await asyncio.gather(*(fetch_group(i) for i in groups))

        manifest_id = entry.get("manifest_message_id")
        if manifest_id:
            manifest_bot = entry.get("manifest_bot", 0)
            if manifest_bot >= len(clients):
                manifest_bot = 0
            manifest_message = await clients[manifest_bot].get_messages(
                entities[manifest_bot], ids=manifest_id
            )
            if manifest_message is not None:
                manifest_path = out / f"dsh-telegram-{entry.get('snapshot_id')}.json"
                await clients[manifest_bot].download_media(
                    manifest_message, file=str(manifest_path)
                )
                log(f"fetched manifest {manifest_path.name}")
        log(f"backup {entry.get('snapshot_id')} restored to {out}")
        return 0
    except SystemExit:
        raise
    except Exception as exc:
        log(f"fetch failed: {type(exc).__name__}: {exc}")
        return 2
    finally:
        for client in clients:
            try:
                await client.disconnect()
            except Exception:
                pass


async def cmd_cleanup(args):
    state = load_json(args.state)
    backups = state.get("backups", []) if isinstance(state, dict) else []
    if not backups:
        log("no backups recorded; nothing to delete")
        return 0
    tokens = all_bot_tokens()
    clients = []
    entities = []
    try:
        for token in tokens:
            client, _ = make_client(token)
            await connect(client, token)
            entities.append(await resolve_entity(client))
            clients.append(client)
        for entry in backups:
            groups = {}
            if entry.get("manifest_message_id"):
                groups.setdefault(entry.get("manifest_bot", 0), []).append(
                    entry["manifest_message_id"]
                )
            for item in entry.get("files", []):
                if item.get("message_id"):
                    groups.setdefault(item.get("bot", 0), []).append(
                        item["message_id"]
                    )
            for bot_index, ids in groups.items():
                if bot_index >= len(clients):
                    bot_index = 0
                await clients[bot_index].delete_messages(entities[bot_index], ids)
            log(f"deleted backup {entry.get('snapshot_id')}")
        return 0
    except SystemExit:
        raise
    except Exception as exc:
        log(f"cleanup failed: {type(exc).__name__}: {exc}")
        return 2
    finally:
        for client in clients:
            try:
                await client.disconnect()
            except Exception:
                pass


async def cmd_prune(args):
    state = load_json(args.state)
    backups = state.get("backups", []) if isinstance(state, dict) else []
    keep_ids = set()
    for entry in backups:
        if entry.get("manifest_message_id"):
            keep_ids.add(entry["manifest_message_id"])
        for item in entry.get("files", []):
            if item.get("message_id"):
                keep_ids.add(item["message_id"])
    log(
        f"keeping {len(keep_ids)} message(s) from "
        f"{len(backups)} recorded backup(s)"
    )
    tokens = all_bot_tokens()
    clients = []
    entities = []
    total = 0
    try:
        for token in tokens:
            client, _ = make_client(token)
            await connect(client, token)
            entities.append(await resolve_entity(client))
            clients.append(client)
        for bot_index, client in enumerate(clients):
            stale = []
            ids = list(range(1, args.scan + 1))
            log(f"bot[{bot_index}]: probing message ids 1..{args.scan}")
            found = 0
            for start in range(0, len(ids), 100):
                chunk = ids[start : start + 100]
                try:
                    batch = await asyncio.wait_for(
                        client.get_messages(entities[bot_index], ids=chunk),
                        timeout=args.timeout,
                    )
                except asyncio.TimeoutError:
                    log(f"bot[{bot_index}]: probe timed out at id {chunk[0]}")
                    continue
                except Exception as exc:
                    log(
                        f"bot[{bot_index}]: probe failed at id {chunk[0]} "
                        f"({type(exc).__name__}: {exc})"
                    )
                    continue
                for message in batch or []:
                    if message is None:
                        continue
                    found += 1
                    text = (message.message or "").strip()
                    name = ""
                    if message.document:
                        for attr in message.document.attributes:
                            if hasattr(attr, "file_name"):
                                name = attr.file_name or ""
                                break
                    looks_dsh = (
                        text.startswith("dsh-state")
                        or text.startswith("dsh speed test")
                        or text.startswith("dsh multi speed")
                        or name.startswith("home-")
                        or name.startswith("work-")
                        or name.startswith("dsh-speed-")
                        or name.startswith("dsh-multi-")
                        or name.startswith("dsh-telegram-")
                    )
                    if looks_dsh and message.id not in keep_ids:
                        stale.append(message.id)
            log(f"bot[{bot_index}]: accessible {found} message(s)")
            if not stale:
                log(f"bot[{bot_index}]: nothing stale")
                continue
            if args.dry_run:
                log(
                    f"bot[{bot_index}]: would delete {len(stale)} message(s): "
                    f"{stale}"
                )
                continue
            for start in range(0, len(stale), 100):
                chunk = stale[start : start + 100]
                await client.delete_messages(entities[bot_index], chunk)
                total += len(chunk)
            log(f"bot[{bot_index}]: deleted {len(stale)} stale message(s)")
        log(f"prune finished; deleted {total} message(s)")
        return 0
    except SystemExit:
        raise
    except Exception as exc:
        log(f"prune failed: {type(exc).__name__}: {exc}")
        return 2
    finally:
        for client in clients:
            try:
                await client.disconnect()
            except Exception:
                pass


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--debug", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    upload = sub.add_parser("upload")
    upload.add_argument("--snapshot", required=True)
    upload.add_argument("--part", action="append", default=[])
    upload.add_argument("--state", required=True)
    upload.add_argument(
        "--keep",
        type=int,
        default=int(os.environ.get("TELEGRAM_BACKUP_KEEP", "2") or "2"),
    )
    upload.add_argument("--final", action="store_true")
    upload.add_argument("--dry-run", action="store_true")
    upload.add_argument(
        "--workers",
        type=int,
        default=int(os.environ.get("TELEGRAM_BACKUP_WORKERS", "4") or "4"),
    )

    speed = sub.add_parser("speed")
    speed.add_argument("--files", type=int, default=1)
    speed.add_argument("--size-mb", type=int, default=200)
    speed.add_argument(
        "--workers",
        type=int,
        default=int(os.environ.get("TELEGRAM_BACKUP_WORKERS", "4") or "4"),
    )

    multi = sub.add_parser("multispeed")
    multi.add_argument("--size-mb", type=int, default=200)
    multi.add_argument(
        "--workers",
        type=int,
        default=int(os.environ.get("TELEGRAM_BACKUP_WORKERS", "4") or "4"),
    )

    probe = sub.add_parser("probe")

    sub.add_parser("bots")

    sub.add_parser("diag")

    sub.add_parser("chat-id")

    resolve = sub.add_parser("resolve")
    resolve.add_argument("--invite", required=True)

    test = sub.add_parser("send-test")
    test.add_argument("--file")

    fetch = sub.add_parser("fetch")
    fetch.add_argument("--state", required=True)
    fetch.add_argument("--snapshot", default="latest")
    fetch.add_argument("--out", required=True)
    fetch.add_argument("--name", action="append", default=[])
    fetch.add_argument(
        "--workers",
        type=int,
        default=int(os.environ.get("TELEGRAM_BACKUP_WORKERS", "4") or "4"),
    )

    cleanup = sub.add_parser("cleanup")
    cleanup.add_argument("--state", required=True)

    prune = sub.add_parser("prune")
    prune.add_argument("--state", required=True)
    prune.add_argument("--scan", type=int, default=200)
    prune.add_argument("--timeout", type=float, default=45.0)
    prune.add_argument("--dry-run", action="store_true")

    return parser


def main():
    logging.basicConfig(
        level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s"
    )
    args = build_parser().parse_args()
    if args.command == "upload" and args.keep < 1:
        fail(3, "--keep must be >= 1")
    if args.command in ("upload", "speed", "fetch", "multispeed") and not 1 <= args.workers <= 32:
        fail(3, "--workers must be between 1 and 32")
    commands = {
        "upload": cmd_upload,
        "speed": cmd_speed,
        "multispeed": cmd_multispeed,
        "probe": cmd_probe,
        "bots": cmd_bots,
        "diag": cmd_diag,
        "chat-id": cmd_chat_id,
        "resolve": cmd_resolve,
        "send-test": cmd_send_test,
        "fetch": cmd_fetch,
        "cleanup": cmd_cleanup,
        "prune": cmd_prune,
    }
    try:
        return asyncio.run(commands[args.command](args))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
