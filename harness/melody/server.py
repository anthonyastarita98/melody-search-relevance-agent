import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from melody.accounts import (
    COOKIE,
    authenticate,
    cookie_secure,
    create_member,
    ensure_admin,
    login_required,
    public_user,
    session_token,
    user_from_token,
)
from melody.agent import ChatStopped, budget_cap, current_model, optimize, run_chat, spend_snapshot
from melody.judge import apply_answer, start_judge
from melody.cluster import cluster_settings, configured, search as cluster_search
from melody.connections import create_test_repo, github_login, test_cluster, test_github
from melody.example import load_example
from melody.rank import score_products
from melody.store import load as load_workspace
from melody.store import documentation_sections, client_files, delete_strategy, import_strategy_library, library_checkout, reset_team, save_artifact, save_categories, save_chat_history, save_chat, chats, delete_chat, save_use_case, save_zip, use_team
from melody.tasks import begin as task_begin, fail as task_fail, finish as task_finish, get as task_get, update as task_update
from melody.store import open_questions, spend_today, answer_question
from melody.tools import TOOLS, call_tool, performance_rows, render_query, ToolError
from melody.cluster import read_mapping, read_settings

STATIC = Path(__file__).resolve().parents[1] / "static"


_OPEN = {"/", "/api/login", "/api/logout", "/api/session"}


def warm_rankings() -> None:
    """Rank every strategy once in the background, so the first chat reply and Performance load do not wait 5 s for it.
    Tests set MELODY_NO_WARM, because a background thread would race their throwaway workspaces."""
    import os
    import threading

    if os.environ.get("MELODY_NO_WARM"):
        return

    def go() -> None:
        try:
            performance_rows()
        except Exception:
            pass

    threading.Thread(target=go, daemon=True).start()


@asynccontextmanager
async def _lifespan(_app):
    import os
    import threading

    ensure_admin()
    if not os.environ.get("MELODY_NO_WARM"):
        def pull() -> None:
            try:
                if library_checkout() is not None:
                    sync_strategy_library(quiet=True)
            except Exception:
                pass

        threading.Thread(target=pull, daemon=True).start()
    warm_rankings()
    yield


app = FastAPI(title="Melody", lifespan=_lifespan)


@app.middleware("http")
async def keep_each_team_in_its_workspace(request: Request, call_next):
    token = None
    if login_required() and request.url.path not in _OPEN and not request.url.path.startswith("/static"):
        user = user_from_token(request.cookies.get(COOKIE, ""))
        if user is None:
            return JSONResponse({"detail": "Sign in."}, status_code=401)
        token = use_team(user["team"])
        request.state.user = user
    try:
        return await call_next(request)
    finally:
        if token is not None:
            reset_team(token)


@app.middleware("http")
async def do_not_cache_the_page(request, call_next):
    response = await call_next(request)
    if request.url.path == "/" or request.url.path.startswith("/static"):
        response.headers["Cache-Control"] = "no-store"
    return response


app.mount("/static", StaticFiles(directory=STATIC), name="static")


class ChatBody(BaseModel):
    message: str
    history: list[dict] = Field(default_factory=list)
    session_id: str = ""


class JudgeAnswerBody(BaseModel):
    id: str
    answer: str


class JudgeRunBody(BaseModel):
    strategy: str = ""


class LoginBody(BaseModel):
    username: str
    password: str


class TeamBody(BaseModel):
    team: str
    username: str
    password: str


class ClusterRequest(BaseModel):
    url: str
    api_key: str = ""
    index: str = ""


class GithubRequest(BaseModel):
    token: str = ""
    owner: str = ""
    repo: str = ""


class GithubCreateRequest(BaseModel):
    token: str = ""
    name: str = "melody-harness-test"


class Intake(BaseModel):
    model_config = {"extra": "allow"}


class OptimizeRequest(BaseModel):
    intake: Intake
    example: dict = Field(default_factory=dict)


class SearchRequest(BaseModel):
    query: str
    products: list[dict]
    weights: dict[str, float]
    exact_fields: list[str] = Field(default_factory=list)


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/api/config")
def config():
    saved = cluster_settings()
    return {
        "model": current_model(),
        "budget_usd": budget_cap(),
        "cluster_url": saved["url"],
        "index": saved["index"],
        "cluster_key_saved": bool(saved["api_key"]),
        "github_login": github_login(),
    }


@app.get("/api/examples/mteb-ecommerce")
def mteb_ecommerce():
    return load_example()


def _cluster_target(body: ClusterRequest) -> tuple[str, str, str]:
    saved = cluster_settings()
    url = (body.url or saved["url"]).strip()
    index = (body.index or saved["index"]).strip()
    key = body.api_key.strip()
    if not key and saved["url"] and url.rstrip("/") == saved["url"]:
        key = saved["api_key"]
    return url, key, index


@app.post("/api/cluster/test")
async def cluster(body: ClusterRequest):
    try:
        url, key, index = _cluster_target(body)
        return await test_cluster(url, key, index)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/github/test")
async def github(body: GithubRequest):
    try:
        return await test_github(body.token, body.owner, body.repo)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/github/create-test-repo")
async def github_create(body: GithubCreateRequest):
    try:
        return await create_test_repo(body.token, body.name)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/optimize")
async def run_optimize(body: OptimizeRequest):
    example = body.example or load_example()
    if not example.get("products") or not example.get("queries"):
        raise HTTPException(status_code=400, detail="Load a catalog before optimizing.")
    try:
        return await optimize(body.intake.model_dump(), example)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


class UseCaseBody(BaseModel):
    model_config = {"extra": "allow"}


class ArtifactBody(BaseModel):
    slot: str
    value: str = ""


class CategoriesBody(BaseModel):
    categories: list[dict]


class CompareBody(BaseModel):
    query: str
    left_id: str = "baseline"
    right_id: str = "title-heavier"
    brands: list[str] = Field(default_factory=list)
    facet_filters: dict[str, list[str]] = Field(default_factory=dict)


class StrategyBody(BaseModel):
    strategy_id: str = "baseline"
    query: str = ""
    note: str = ""
    question: str = ""


class SlotBody(BaseModel):
    slot: str


class ChatHistoryBody(BaseModel):
    entries: list[dict] = Field(default_factory=list)
    chat_id: str = ""
    title: str = ""
    session_id: str | None = None


class ChatIdBody(BaseModel):
    chat_id: str


@app.get("/api/session")
def session(request: Request):
    if not login_required():
        return {"required": False, "user": None, "team": "", "team_name": "This computer", "admin": False}
    user = user_from_token(request.cookies.get(COOKIE, ""))
    if user is None:
        return {"required": True, "user": None, "team": "", "team_name": "", "admin": False}
    return public_user(user)


@app.post("/api/login")
def login(body: LoginBody):
    if not login_required():
        raise HTTPException(status_code=400, detail="Login is off on this machine.")
    user = authenticate(body.username, body.password)
    if user is None:
        raise HTTPException(status_code=401, detail="The username or password is wrong.")
    response = JSONResponse(public_user(user))
    response.set_cookie(
        COOKIE,
        session_token(user["username"]),
        httponly=True,
        samesite="lax",
        secure=cookie_secure(),
        max_age=14 * 24 * 3600,
        path="/",
    )
    return response


@app.post("/api/logout")
def logout():
    response = JSONResponse({"ok": True})
    response.delete_cookie(COOKIE, path="/")
    return response


@app.post("/api/teams")
def add_team(body: TeamBody, request: Request):
    user = getattr(request.state, "user", None)
    if not login_required() or user is None or not user.get("admin"):
        raise HTTPException(status_code=403, detail="Only an admin can add a search team.")
    try:
        return create_member(body.team, body.username, body.password, admin=False)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/strategies/delete")
def remove_strategy(body: StrategyBody):
    try:
        removed = delete_strategy(body.strategy_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"removed": removed, "workspace": load_workspace()}


def sync_strategy_library(quiet: bool = False) -> dict:
    """Pull the strategy library and import strategies teammates added or changed. Runs on its own at startup and
    whenever the library is saved under Artifacts, so there is no button for it."""
    root = library_checkout()
    if root is None:
        raise HTTPException(status_code=400, detail="Connect the strategy library in Artifacts. It is a separate checkout from search-api and search-ui.")
    if (root / ".git").is_dir():
        import subprocess
        head = subprocess.run(["git", "rev-parse", "--verify", "HEAD"], cwd=root, capture_output=True, text=True, timeout=30, check=False)
        if head.returncode == 0:
            result = subprocess.run(["git", "pull", "--ff-only"], cwd=root, capture_output=True, text=True, timeout=60, check=False)
            if result.returncode != 0 and not quiet:
                raise HTTPException(status_code=400, detail=(result.stderr or result.stdout or "git pull failed")[-400:])
    try:
        report = import_strategy_library()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    report["workspace"] = load_workspace()
    return report


@app.post("/api/strategy-library/pull")
def pull_strategy_library():
    return sync_strategy_library()


@app.get("/api/workspace")
def workspace():
    from melody.imports import add_judged_queries_to_categories

    try:
        add_judged_queries_to_categories()  # your judged queries join the test set as soon as their files appear
    except Exception:
        pass
    return load_workspace()


@app.post("/api/categories/infer")
def infer_categories_route():
    """Infer categories from the documents in the background. The page watches the task and reloads when it is done."""
    import asyncio
    import threading

    from melody.infer import infer_categories
    from melody.tasks import begin, fail, finish, update

    task_id = begin("infer_categories", "Inferring categories from the documents.")

    def progress(text: str, done: int, total: int) -> None:
        update(task_id, message=text, done=done, total=total)

    def go() -> None:
        try:
            result = asyncio.run(infer_categories(progress))
            finish(task_id, result["summary"], result=result)
        except Exception as exc:
            fail(task_id, str(exc))

    threading.Thread(target=go, daemon=True).start()
    return {"task_id": task_id}


class ToggleBody(BaseModel):
    on: bool


@app.get("/api/settings/auto-accept")
def get_auto_accept():
    from melody.agent import auto_accept_suggestions

    return {"on": auto_accept_suggestions()}


@app.post("/api/settings/auto-accept")
def set_auto_accept(body: ToggleBody):
    """On: Melody acts on her own suggestions and explains them. Off: she asks first, with accept, experiment, or reject."""
    from melody.store import load, save

    data = load()
    data["auto_accept_suggestions"] = bool(body.on)
    save(data)
    return {"on": data["auto_accept_suggestions"]}


@app.get("/api/imports")
def imports_summary():
    from melody.imports import summary

    return summary()


@app.post("/api/chat/history")
def chat_history(body: ChatHistoryBody):
    if not body.chat_id:
        return {"chats": [], "chat_history": save_chat_history(body.entries)}
    return {"chats": save_chat(body.chat_id, body.entries, body.title, body.session_id)}


class DatasetBody(BaseModel):
    name: str


@app.get("/api/performance/csv")
def performance_download(strategy_id: str):
    """Per-query results for one strategy, as a CSV the browser downloads."""
    from fastapi.responses import Response

    from melody.tools import performance_csv

    try:
        text, filename = performance_csv(strategy_id)
    except ToolError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return Response(text, media_type="text/csv", headers={"content-disposition": f'attachment; filename="{filename}"'})


@app.get("/api/datasets")
def datasets():
    from melody.example import active_dataset, available_datasets

    return {"active": active_dataset(), "datasets": available_datasets()}


@app.post("/api/dataset")
def dataset_switch(body: DatasetBody):
    """Switch the workspace to another dataset. Each dataset keeps its own strategies, grades, and chats."""
    from melody.store import switch_dataset

    try:
        workspace = switch_dataset(body.name)
        warm_rankings()
        return {"workspace": workspace}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/chats")
def chat_tabs():
    return {"chats": chats()}


@app.post("/api/chats/delete")
def chat_delete(body: ChatIdBody):
    return {"chats": delete_chat(body.chat_id)}


@app.post("/api/use-case")
def use_case(body: UseCaseBody):
    return save_use_case(body.model_dump())


@app.post("/api/use-case/clear")
def clear_use_case():
    """Empty the use case, so the user can describe their own search from scratch."""
    return save_use_case({})


@app.post("/api/artifacts")
def artifacts(body: ArtifactBody):
    try:
        saved = save_artifact(body.slot, body.value)
        if body.slot == "strategy_library" and body.value.strip():
            try:
                sync_strategy_library(quiet=True)
            except Exception:
                pass
        return saved
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/artifacts/zip")
async def artifact_zip(slot: str = Form(...), file: UploadFile = File(...)):
    try:
        return save_zip(slot, await file.read(), file.filename or "")
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/categories")
def categories(body: CategoriesBody):
    try:
        return {"categories": save_categories(body.categories)}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/performance")
def performance_report():
    from melody.judge import queries_without_relevant
    return {"strategies": performance_rows(), "spend": spend_today(), "questions": open_questions(), "no_relevant": queries_without_relevant()}


@app.post("/api/measure")
async def measure_strategy(body: StrategyBody):
    try:
        result = await call_tool("measure", {"name": body.strategy_id})
        return result["run"]
    except ToolError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/compare")
async def compare(body: CompareBody):
    try:
        result = await call_tool("compare", {"query": body.query, "left": body.left_id, "right": body.right_id, "brands": body.brands, "filters": body.facet_filters})
        from melody.tools import remember_compare

        try:
            remember_compare(result)  # in Melody's context, so the user can ask about what is on screen
        except Exception:
            pass
        return result
    except ToolError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/architecture")
async def architecture(query: str = "", strategy_id: str = ""):
    from melody.example import load_example

    query = query.strip() or next((q["query"] for q in load_example().get("queries") or []), "search")
    rendered = render_query(query, strategy_id or None)
    rendered["typed_query"] = query
    from melody.cluster import read_index

    live = None
    try:
        live = await read_index(rendered["index"]) if rendered["cluster"] else None
    except Exception:
        live = None
    # The strategy's own index when the cluster has it; otherwise what Melody would create for this strategy.
    rendered["index_source"] = "cluster" if live else ("not_built" if rendered["cluster"] else "no_cluster")
    rendered["settings"] = (live or rendered["planned_mapping"])["settings"]
    rendered["mapping"] = (live or rendered["planned_mapping"])["mappings"]
    rendered["client_files"] = client_files(rendered["strategy_id"])
    rendered["strategy_library"] = str(library_checkout() or "")
    return rendered


@app.get("/api/documentation")
def documentation(strategy_id: str = ""):
    return {"sections": documentation_sections()}


@app.get("/api/spend")
def spend():
    return {"spend": spend_today(), "cap_usd": budget_cap()}


class RubricBody(BaseModel):
    text: str | None = None
    category: str = ""
    notes: str | None = None


@app.post("/api/judge/rubric")
def judge_rubric(body: RubricBody):
    """Save the general rubric, or one category's notes under it."""
    from melody.judge import set_category_notes, set_general_rubric

    if body.category:
        set_category_notes(body.category, body.notes or "")
        return {"message": f"Saved the notes for {body.category}. The judge reads them under the general rubric." if body.notes else f"Removed the notes for {body.category}."}
    set_general_rubric(body.text or "")
    return {"message": "Saved the rubric. The judge uses it for every category on its next run. Results it already graded keep their grades."}


@app.get("/api/judge/questions")
def judge_questions():
    return {"questions": open_questions()}


@app.get("/api/judge/page")
def judge_page():
    """Everything the Judging page shows: open questions, the auto-accept switch, strategies, and the cost estimate."""
    from melody.judge import GENERAL_RUBRIC, DEFAULT_RUBRIC, auto_accept, general_rubric, judge_estimate_cached, judge_state, llm_grade_count
    from melody.store import list_categories

    rows = performance_rows()
    notes = {k: v for k, v in (judge_state().get("rubrics") or {}).items() if v and v != DEFAULT_RUBRIC}
    return {
        "general_rubric": general_rubric(),
        "llm_grades": llm_grade_count(),
        "llm_grades_by_category": {c["name"]: llm_grade_count(c["name"]) for c in list_categories()},
        "default_rubric": GENERAL_RUBRIC,
        "category_notes": notes,
        "categories": [c["name"] for c in list_categories()],
        # Rubric questions from older workspaces no longer block grading, so the page leaves them out.
        "questions": [q for q in open_questions() if q.get("kind") != "rubric"],
        "auto_accept": auto_accept(),
        "strategies": [{"id": r["id"], "label": r["label"], "sources": r["sources"]} for r in rows],
        "judge_estimate": judge_estimate_cached(),
    }


class AcceptBody(BaseModel):
    category: str = ""


@app.post("/api/judge/accept")
def judge_accept(body: AcceptBody):
    from melody.judge import accept_proposals

    count = accept_proposals(body.category)
    return {"message": f"Kept the judge's grade on {count} documents.", "accepted": count, "questions": open_questions()}


class JudgeSettingsBody(BaseModel):
    auto_accept: bool


@app.post("/api/judge/settings")
def judge_settings(body: JudgeSettingsBody):
    from melody.judge import set_auto_accept

    result = set_auto_accept(body.auto_accept)
    note = "The judge will keep its own grades from now on." if body.auto_accept else "The judge will ask you about grades it is unsure of."
    if result["accepted"]:
        note += f" Kept its grade on the {result['accepted']} documents that were waiting."
    return {**result, "message": note, "questions": open_questions()}


@app.post("/api/judge/answer")
def judge_answer(body: JudgeAnswerBody):
    try:
        row = answer_question(body.id, body.answer)
        note = apply_answer(row)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"message": note, "questions": open_questions(), "workspace": load_workspace()}


class DefaultRubricBody(BaseModel):
    category: str


@app.post("/api/judge/default-rubric")
def judge_default_rubric(body: DefaultRubricBody):
    from melody.judge import use_default_rubric

    note = use_default_rubric(body.category)
    return {"message": note, "questions": open_questions(), "workspace": load_workspace()}


class RegradeBody(BaseModel):
    category: str = ""
    strategy: str = ""


@app.post("/api/judge/regrade")
def judge_regrade(body: RegradeBody):
    """Clear the judge's grades and run it again, so the current rubric applies to every result."""
    from melody.judge import drop_all_llm_grades

    dropped = drop_all_llm_grades(body.category)
    try:
        started = start_judge(body.strategy or None)
    except ToolError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    started["summary"] = f"Cleared {dropped} LLM grades. " + started.get("summary", "")
    return started


@app.post("/api/judge/run")
def judge_run(body: JudgeRunBody):
    try:
        return start_judge(body.strategy or None)
    except ToolError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


async def _stop_when_the_browser_disconnects(request: Request, work):
    task = asyncio.ensure_future(work)
    try:
        while not task.done():
            if await request.is_disconnected():
                task.cancel()
                break
            await asyncio.wait({task}, timeout=0.25)
        return await task
    except asyncio.CancelledError:
        task.cancel()
        raise


def call_tool_sync(name: str, arguments: dict) -> dict:
    return asyncio.run(call_tool(name, arguments))


@app.get("/api/tasks/{task_id}")
def task_status(task_id: str):
    found = task_get(task_id)
    if not found:
        raise HTTPException(status_code=404, detail="That task is not running.")
    return found


MUTATING_TOOLS = {
    "save_use_case", "update_categories", "create_strategy", "edit_strategy", "delete_strategy",
    "setup_index", "ingest", "judgments", "answer_question", "documentation", "artifacts", "schema", "strategy_library", "ship",
}


@app.post("/api/chat")
async def chat(body: ChatBody, request: Request):
    """The one chat route. The model picks tools; the reply is short and the activity trail shows each step."""
    text = (body.message or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="Type a message first.")
    try:
        result = await _stop_when_the_browser_disconnects(request, run_chat(text, body.history, session_id=body.session_id))
    except asyncio.CancelledError:
        raise HTTPException(status_code=499, detail="Stopped.") from None
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    changed = any(item["ok"] and item["name"] in MUTATING_TOOLS for item in result["activity"])
    result["workspace"] = load_workspace() if changed else None
    return result


@app.post("/api/chat/start")
def chat_start(body: ChatBody):
    """Start a chat turn in the background. The page polls the task for each step, then reads the reply from it."""
    text = (body.message or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="Type a message first.")
    task_id = task_begin("chat", "Thinking")
    task_update(task_id, stage="thinking", steps=[])
    history = list(body.history or [])
    session_id = body.session_id

    def progress(event: dict) -> None:
        current = task_get(task_id)
        if current.get("cancel"):
            raise ChatStopped("Stopped.")
        steps = list(current.get("steps") or [])
        if event["stage"] == "tool":
            steps.append({"tool": event.get("tool", ""), "title": event.get("title", ""), "text": event["text"]})
        task_update(task_id, message=event["text"], stage=event["stage"], steps=steps)

    def go() -> None:
        try:
            result = asyncio.run(run_chat(text, history, progress, session_id))
            changed = any(item["ok"] and item["name"] in MUTATING_TOOLS for item in result["activity"])
            result["workspace"] = load_workspace() if changed else None
            task_finish(task_id, "Done", stage="done", result=result)
        except ChatStopped:
            task_finish(task_id, "Stopped", stage="stopped", result={"reply": "Stopped.", "options": [], "activity": [], "questions": [], "usage": spend_snapshot()})
        except Exception as exc:
            task_fail(task_id, str(exc))

    import threading
    threading.Thread(target=go, daemon=True).start()
    return {"task_id": task_id}


@app.post("/api/chat/stop/{task_id}")
def chat_stop(task_id: str):
    if not task_get(task_id):
        raise HTTPException(status_code=404, detail="That chat is not running.")
    task_update(task_id, cancel=True, message="Stopping")
    return {"ok": True}


@app.post("/api/shipping/pr")
def shipping_pr(body: SlotBody):
    try:
        return call_tool_sync("ship", {"action": "pr", "slot": body.slot})
    except ToolError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/shipping/test")
def shipping_test(body: SlotBody):
    try:
        return call_tool_sync("ship", {"action": "test", "slot": body.slot})
    except ToolError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/search")
async def search(body: SearchRequest):
    if configured():
        try:
            hits = await cluster_search(body.query, body.weights)
            return {"hits": hits, "engine": "elasticsearch"}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
    ranked = score_products(body.query, body.products, body.weights, body.exact_fields)
    return {"hits": ranked[:8], "engine": "local"}
