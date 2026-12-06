import json
from pathlib import Path
from importlib import resources
import tomlkit
from pydantic import BaseModel
from typing import Literal, Optional

KAGE_GLOBAL_DIR = Path.home() / ".kage"
KAGE_CONFIG_PATH = KAGE_GLOBAL_DIR / "config.toml"
KAGE_DB_PATH = KAGE_GLOBAL_DIR / "kage.db"
KAGE_LOGS_DIR = KAGE_GLOBAL_DIR / "logs"
KAGE_AGENTS_DIR = KAGE_GLOBAL_DIR / "agents"

DEFAULT_AGENT_NAME = "kage"


class CommandDef(BaseModel):
    """CLIの呼び出しテンプレートを定義する（パーサー設定は含まない）"""

    template: list[str]


class ProviderConfig(BaseModel):
    """commandを参照し、パーサー設定を付与したプロバイダー定義"""

    command: str
    parser: str = "raw"
    parser_args: str = ""
    model: Optional[str] = None
    models: list[str] = []
    model_flag: Optional[str] = "--model"

    @property
    def effective_models(self) -> list[Optional[str]]:
        """フォールバック用のモデル候補を返す。models があればそれを優先。"""
        if self.models:
            return self.models
        if self.model:
            return [self.model]
        return [None]


class AgentConfig(BaseModel):
    """Agent（トップ概念）設定: project / connector / memory / system_prompt を所有する独立人格。"""

    name: str
    system_prompt: Optional[str] = None
    working_dir: Optional[str] = None
    extra_project_dirs: list[str] = []
    provider: Optional[str] = None


def follow_up_enabled(settings: object) -> bool:
    """Only the TOML boolean true opts a connector in."""
    return isinstance(settings, dict) and settings.get("enabled") is True


class ConnectorConfig(BaseModel):
    follow_up: object = None


class DiscordConnectorConfig(ConnectorConfig):
    type: str = "discord"
    poll: bool = False
    realtime: bool = False
    bot_token: str = ""
    channel_id: str = ""
    user_id: Optional[str] = None
    history_limit: int = 10
    max_age_seconds: int = 600
    system_prompt: Optional[str] = None
    working_dir: Optional[str] = None
    agent: Optional[str] = None


class SlackConnectorConfig(ConnectorConfig):
    type: str = "slack"
    poll: bool = False
    realtime: bool = False
    bot_token: str = ""
    channel_id: str = ""
    user_id: Optional[str] = None
    history_limit: int = 10
    max_age_seconds: int = 600
    system_prompt: Optional[str] = None
    working_dir: Optional[str] = None
    agent: Optional[str] = None


class TelegramConnectorConfig(ConnectorConfig):
    type: str = "telegram"
    poll: bool = False
    realtime: bool = False
    bot_token: str = ""
    chat_id: str = ""
    user_id: Optional[str] = None
    business_connection_id: str | None = None
    history_limit: int = 10
    max_age_seconds: int = 600
    system_prompt: Optional[str] = None
    working_dir: Optional[str] = None
    agent: Optional[str] = None


class GlobalConfig(BaseModel):
    model_config = {"extra": "ignore"}
    working_dir: Optional[str] = None
    default_ai_engine: Optional[str] = None
    log_level: str = "INFO"
    ui_port: int = 8484
    ui_host: str = "127.0.0.1"
    timezone: str = "UTC"  # cron式のタイムゾーン評価基準
    env_path: Optional[str] = None  # cron実行時に復元するPATH環境変数
    system_prompt: str = ""  # デフォルトのシステムプロンプト
    run_retention_count: int = 100  # 保持する実行履歴数
    default_agent: str = DEFAULT_AGENT_NAME
    commands: dict[str, CommandDef] = {}
    providers: dict[str, ProviderConfig] = {}
    connectors: dict[str, dict] = {}
    agents: dict[str, AgentConfig] = {}


PROMPT_PLACEHOLDER = "{prompt}"
MODEL_PLACEHOLDER = "{model}"
MODEL_ARGS_PLACEHOLDER = "{model_args}"


def _load_toml_file(path: Path) -> dict:
    """TOMLファイルを読み込んで辞書として返す。存在しない場合は空の辞書。"""
    if not path.exists():
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = tomlkit.load(f)
            return data.unwrap() if hasattr(data, "unwrap") else dict(data)
    except Exception:
        return {}


def _deep_merge(base: dict, override: dict) -> dict:
    """辞書を再帰的にマージする。overrideが優先される。
    commands / providers のような辞書キーはマージされる（上書きではなく追加）。
    """
    result = dict(base)
    for key, value in override.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def _load_default_config() -> dict:
    """ライブラリ同梱の default_config.toml を読み込む"""
    try:
        pkg_files = resources.files("kage")
        toml_path = pkg_files.joinpath("default_config.toml")
        with toml_path.open("r", encoding="utf-8") as f:
            return dict(tomlkit.load(f))
    except Exception:
        return {}


def get_global_config(workspace_dir: Optional[Path] = None) -> GlobalConfig:
    """
    設定をマージして GlobalConfig を返す。
    優先度（高い順）:
    1. .kage/config.local.toml
    2. .kage/config.toml
    3. ~/.kage/config.toml
    4. library defaults
    """
    # 1. ライブラリデフォルト
    merged = _load_default_config()

    # 2. ユーザーグローバル設定 (~/.kage/config.toml)
    user_config = _load_toml_file(KAGE_CONFIG_PATH)
    merged = _deep_merge(merged, user_config)

    # 3. ワークスペース設定 (.kage/config.toml)
    ws_dir = workspace_dir or Path.cwd()
    ws_config_path = ws_dir / ".kage" / "config.toml"
    ws_config = _load_toml_file(ws_config_path)
    merged = _deep_merge(merged, ws_config)

    # 4. ワークスペースローカル設定 (.kage/config.local.toml)
    ws_local_config_path = ws_dir / ".kage" / "config.local.toml"
    ws_local_config = _load_toml_file(ws_local_config_path)
    merged = _deep_merge(merged, ws_local_config)

    # 5. agents.<name> に `name` が未設定なら TOML 表名で補完（安全網）
    agents_raw = merged.get("agents")
    if isinstance(agents_raw, dict):
        for key, agent_cfg in list(agents_raw.items()):
            if isinstance(agent_cfg, dict) and "name" not in agent_cfg:
                agent_cfg["name"] = str(key)

    try:
        return GlobalConfig(**merged)
    except Exception:
        return GlobalConfig()


def get_project_connector_names(config: GlobalConfig, project_dir: Path) -> set[str]:
    """Select connectors declared by the project or bound to its workspace."""
    ws_config = _load_toml_file(project_dir / ".kage" / "config.toml")
    ws_local = _load_toml_file(project_dir / ".kage" / "config.local.toml")
    settings_by_name = _deep_merge(ws_config, ws_local).get("connectors")
    names = set(settings_by_name) if isinstance(settings_by_name, dict) else set()
    for name, settings in config.connectors.items():
        if name in names:
            continue
        agent_name = settings.get("agent") or config.default_agent
        agent = config.agents.get(agent_name) if isinstance(agent_name, str) else None
        working_dir = (agent.working_dir if agent else None) or settings.get("working_dir")
        if not isinstance(working_dir, str):
            continue
        try:
            workspace = Path(working_dir).expanduser()
            if workspace.is_absolute() and workspace.resolve() == project_dir:
                names.add(name)
        except (OSError, ValueError, RuntimeError):
            continue
    return names


def get_system_prompt(workspace_dir: Optional[Path] = None) -> str:
    """
    システムプロンプトを取得する。
    優先度: .kage/system_prompt.md > ~/.kage/system_prompt.md > config内のsystem_prompt
    """
    ws_dir = workspace_dir or Path.cwd()

    # 1. Workspace MD
    ws_md = ws_dir / ".kage" / "system_prompt.md"
    if ws_md.exists():
        return ws_md.read_text(encoding="utf-8").strip()

    # 2. Global MD
    global_md = KAGE_GLOBAL_DIR / "system_prompt.md"
    if global_md.exists():
        return global_md.read_text(encoding="utf-8").strip()

    # 3. Config
    config = get_global_config(workspace_dir=ws_dir)
    return config.system_prompt


def get_user_overrides(workspace_dir: Optional[Path] = None) -> dict:
    """
    ユーザー設定とワークスペース設定のみをマージして返す（ライブラリデフォルトは含めない）。
    UI表示用。
    """
    user_config = _load_toml_file(KAGE_CONFIG_PATH)
    ws_dir = workspace_dir or Path.cwd()
    ws_config_path = ws_dir / ".kage" / "config.toml"
    ws_config = _load_toml_file(ws_config_path)
    ws_local_config_path = ws_dir / ".kage" / "config.local.toml"
    ws_local_config = _load_toml_file(ws_local_config_path)

    merged = _deep_merge(user_config, ws_config)
    return _deep_merge(merged, ws_local_config)


def build_model_args(
    provider: Optional[ProviderConfig],
    selected_model: Optional[str] = None,
) -> list[str]:
    """Provider設定から model 用 CLI 引数列を組み立てる。"""
    model = (
        selected_model
        if selected_model is not None
        else (provider.model if provider else None)
    )
    if not model:
        return []
    if provider and provider.model_flag:
        return [provider.model_flag, model]
    return [model]


def render_command_template(
    template: list[str],
    prompt: str,
    provider: Optional[ProviderConfig] = None,
    extra_args: Optional[list[str]] = None,
    auto_inject_model: bool = True,
    selected_model: Optional[str] = None,
) -> list[str]:
    """テンプレート内の {prompt}/{model}/{model_args} を展開する。"""
    model = (
        selected_model
        if selected_model is not None
        else (provider.model if provider and provider.model else None)
    )
    model_args = build_model_args(provider, selected_model=selected_model)
    rendered: list[str] = []
    model_consumed = False
    has_explicit_model_placeholder = any(
        raw_part == MODEL_ARGS_PLACEHOLDER or MODEL_PLACEHOLDER in raw_part
        for raw_part in template
    )

    for raw_part in template:
        if raw_part == MODEL_ARGS_PLACEHOLDER:
            rendered.extend(model_args)
            model_consumed = True
            continue

        if MODEL_PLACEHOLDER in raw_part:
            if model is None:
                if (
                    raw_part == MODEL_PLACEHOLDER
                    and provider
                    and provider.model_flag
                    and rendered
                    and rendered[-1] == provider.model_flag
                ):
                    rendered.pop()
                model_consumed = True
                continue
            else:
                rendered.append(raw_part.replace(MODEL_PLACEHOLDER, model))
            model_consumed = True
            continue

        if PROMPT_PLACEHOLDER in raw_part:
            if (
                auto_inject_model
                and model_args
                and not model_consumed
                and not has_explicit_model_placeholder
            ):
                rendered.extend(model_args)
                model_consumed = True
            rendered.append(raw_part.replace(PROMPT_PLACEHOLDER, prompt))
            continue

        rendered.append(raw_part)

    if (
        auto_inject_model
        and model_args
        and not model_consumed
        and not has_explicit_model_placeholder
    ):
        rendered.extend(model_args)

    if extra_args:
        rendered.extend(extra_args)

    return rendered


def _infer_toml_value(value: str):
    """CLI入力文字列を TOML に保存する値へ軽く型推論する。"""
    if value.lower() == "true":
        return True
    if value.lower() == "false":
        return False
    if value.isdigit():
        return int(value)
    if value.startswith("[") and value.endswith("]"):
        try:
            parsed = json.loads(value)
            if isinstance(parsed, list):
                return parsed
        except Exception:
            pass
    return value


def _set_nested_toml_value(doc, dotted_key: str, value):
    """dot notation のキーで TOML ドキュメントへ値を設定する。"""
    parts = [part for part in dotted_key.split(".") if part]
    if not parts:
        raise ValueError("key must not be empty")

    current = doc
    for part in parts[:-1]:
        existing = current.get(part)
        if existing is None:
            current[part] = tomlkit.table()
            existing = current[part]
        elif not hasattr(existing, "get"):
            raise ValueError(f"Cannot set nested key under non-table value: {part}")
        current = existing

    current[parts[-1]] = value


def _get_config_path(
    scope: Literal["global", "project", "local"],
    workspace_dir: Optional[Path] = None,
) -> Path:
    if scope == "global":
        return KAGE_CONFIG_PATH

    ws_dir = workspace_dir or Path.cwd()
    if scope == "local":
        return ws_dir / ".kage" / "config.local.toml"
    return ws_dir / ".kage" / "config.toml"


def set_config_value(
    key: str,
    value: str,
    is_global: bool = True,
    workspace_dir: Optional[Path] = None,
    scope: Optional[Literal["global", "project", "local"]] = None,
):
    """
    設定値を TOML ファイルに保存する。階層化されたキー (e.g. 'ui_port') に対応。
    """
    resolved_scope = scope or ("global" if is_global else "project")
    path = _get_config_path(resolved_scope, workspace_dir=workspace_dir)

    # 既存のファイルを読み込む（コメント等を保持するため tomlkit をそのまま使う）
    if path.exists():
        with open(path, "r", encoding="utf-8") as f:
            doc = tomlkit.load(f)
    else:
        doc = tomlkit.document()
        if not path.parent.exists():
            path.parent.mkdir(parents=True, exist_ok=True)

    v = _infer_toml_value(value)
    _set_nested_toml_value(doc, key, v)

    with open(path, "w", encoding="utf-8") as f:
        tomlkit.dump(doc, f)
    # typer.echo は main.py 側で出すか、ここで行うならインポートが必要
    print(f"Updated {key} = {v} in {path}")


def setup_global():
    """グローバルディレクトリの初期化のみ行う。
    デフォルト設定はライブラリに同梱されているため、config.toml は生成しない。
    ユーザーが上書きしたい場合のみ ~/.kage/config.toml を作成する。
    """
    KAGE_GLOBAL_DIR.mkdir(parents=True, exist_ok=True)
    KAGE_LOGS_DIR.mkdir(parents=True, exist_ok=True)


def setup_local(target_dir: Path = None):
    if target_dir is None:
        target_dir = Path.cwd()

    kage_local_dir = target_dir / ".kage"
    tasks_dir = kage_local_dir / "tasks"
    tasks_dir.mkdir(parents=True, exist_ok=True)

    import locale

    sample_md_path = tasks_dir / "ocr_benchmark.md"
    if not sample_md_path.exists():
        # Locale detection for default language
        lang = "en"
        try:
            loc, _ = locale.getlocale()
            if loc and loc.startswith("ja"):
                lang = "ja"
        except Exception:
            pass

        # Check env var for overriding locale (useful for tests or specific environments)
        import os

        if os.environ.get("LANG", "").startswith("ja"):
            lang = "ja"

        if lang == "ja":
            template = """---
name: OCR Benchmark (Sample)
cron: "0 3 * * *"
active: false
mode: autostop
---

# Task: PDFのOCR精度測定ベンチマーク

PDFからテキストを抽出する最適な無料OCRモデルを選定するため、ベンチマークテストを実施してください。一晩かけて1つずつモデルを検証し、最終的な比較レポートを作成してください。

1. **データ準備**: サンプルPDFが存在しない場合は、テスト用に適当な日本語のダミーPDFを作成（またはダウンロード）してください。
2. **モデル検証**: 以下のOCRツールを1回の実行（run）につき1つずつインストール・実行し、テキスト抽出の精度と処理速度を計測してください。
   - Tesseract OCR (with jpn data)
   - EasyOCR
   - PaddleOCR
   - marker (Surya)
3. **レポート作成**: すべての検証が完了したら、`ocr_benchmark_report.md` をルートディレクトリに作成し、各モデルの精度、速度、導入のしやすさなどを比較した表を出力してください。
4. **終了**: レポートが出力されたら、すべてのサブタスクを 'done' にしてこのタスクを停止してください。
"""
        else:
            template = """---
name: OCR Benchmark (Sample)
cron: "0 3 * * *"
active: false
mode: autostop
---

# Task: PDF OCR Accuracy Benchmark

We need to select the best free OCR model for extracting text from PDFs. Please conduct a benchmark test overnight, evaluating one model per run, and create a final comparison report.

1. **Data Prep**: If a sample PDF doesn't exist, create (or download) a dummy PDF with varied text layouts for testing.
2. **Model Evaluation**: Install and run one of the following OCR tools per execution run. Measure text extraction accuracy and processing speed.
   - Tesseract OCR
   - EasyOCR
   - PaddleOCR
   - marker (Surya)
3. **Reporting**: Once all evaluations are complete, generate `ocr_benchmark_report.md` in the root directory. Include a comparison table showing accuracy, speed, and ease of setup for each model.
4. **Completion**: After the report is generated, mark all sub-tasks as 'done' to stop this task automatically.
"""
        sample_md_path.write_text(template, encoding="utf-8")
