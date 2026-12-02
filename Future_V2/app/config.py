from enum import StrEnum

from pydantic import Field
try:
    from pydantic import model_validator
except ImportError:
    from pydantic import root_validator
    def model_validator(mode="after"):
        def decorator(f):
            def wrapper(cls, values):
                class Mock:
                    pass
                m = Mock()
                if isinstance(values, dict):
                    for k, v in values.items():
                        setattr(m, k, v)
                f(m)
                return values
            return root_validator(allow_reuse=True)(wrapper)
        return decorator

try:
    from pydantic_settings import BaseSettings, SettingsConfigDict
except ImportError:  # Keep tests/imports usable before optional settings dependency is installed.
    import os

    from dotenv import dotenv_values
    from pydantic import BaseModel
    class BaseSettings(BaseModel):  # type: ignore[no-redef]
        def __init__(self, **values):
            file_values = dotenv_values(".env")
            fields = getattr(self.__class__, "model_fields", getattr(self.__class__, "__fields__", {}))
            for name in fields:
                env = name.upper()
                if name not in values:
                    if env in os.environ:
                        values[name] = os.environ[env]
                    elif env in file_values and file_values[env] is not None:
                        values[name] = file_values[env]
            super().__init__(**values)
    def SettingsConfigDict(**kwargs): return kwargs  # type: ignore[no-redef]

class TradingMode(StrEnum):
    backtest = "backtest"; paper = "paper"; okx_demo = "okx_demo"; live = "live"

class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    okx_api_key: str = ""; okx_secret_key: str = ""; okx_passphrase: str = ""
    okx_demo_trading: bool = True; openai_api_key: str = ""; openai_model: str = "gpt-5.4-mini"; openai_base_url: str = "https://api.openai.com/v1"
    trading_mode: TradingMode = TradingMode.paper
    database_url: str = "sqlite+aiosqlite:///./crypto.db"; redis_url: str = "redis://localhost:6379/0"
    max_position_pct: float = Field(.10, ge=0, le=1); position_size_headroom: float = Field(.95, gt=0, le=1)
    target_margin_usdt: float = Field(3.5, gt=0)
    target_leverage: int = Field(35, ge=1, le=100)
    strategy_bar: str = "15m"
    strategy_htf_bar: str = "1H"
    strategy_min_stop_pct: float = Field(.008, gt=0, le=1)
    strategy_risk_reward: float = Field(1.5, gt=0)
    tp1_pct: float = Field(.012, gt=0, le=1)
    tp1_close_pct: float = Field(.40, gt=0, le=1)
    tp2_pct: float = Field(.020, gt=0, le=1)
    tp2_close_pct: float = Field(.30, gt=0, le=1)
    tp3_pct: float = Field(.030, gt=0, le=1)
    tp3_close_pct: float = Field(.30, gt=0, le=1)
    tp4_pct: float = Field(.040, gt=0, le=1)
    tp5_pct: float = Field(.050, gt=0, le=1)
    tp6_pct: float = Field(.065, gt=0, le=1)
    tp7_pct: float = Field(.080, gt=0, le=1)
    max_total_exposure_pct: float = Field(.30, ge=0, le=1)
    max_open_positions_small_account: int = Field(1, ge=1, le=10)
    consecutive_loss_pause_count: int = Field(3, ge=1, le=20)
    same_symbol_loss_pause_count: int = Field(2, ge=1, le=20)
    loss_pause_seconds: int = Field(1800, ge=0)
    minimum_trade_risk_reward: float = Field(1.5, gt=0)
    risk_per_trade_pct: float = Field(.005, ge=0, le=1); daily_loss_limit_pct: float = Field(.02, ge=0, le=1)
    max_drawdown_pct: float = Field(.10, ge=0, le=1); max_spread_pct: float = Field(.001, ge=0)
    max_slippage_pct: float = Field(.002, ge=0); enable_live_trading: bool = False
    live_execution_enabled: bool = False
    live_execution_confirmation: str = ""
    live_dry_run: bool = True
    live_margin_mode: str = "isolated"
    live_max_leverage: int = Field(50, ge=1, le=100)
    live_trailing_stop_enabled: bool = True
    breakeven_offset_pct: float = Field(0.0015, ge=0.0, le=0.01)
    allowed_symbols: tuple[str, ...] = ("BTC-USDT", "ETH-USDT", "SOL-USDT", "BNB-USDT", "XRP-USDT", "DOGE-USDT", "TRX-USDT", "AVAX-USDT", "LINK-USDT", "XAU-USDT")
    discord_webhook_url: str = ""
    otel_service_name: str = "crypto-agent"
    otel_exporter_otlp_endpoint: str = ""
    consensus_score_threshold: float = Field(0.650, ge=0.0, le=1.0)
    enable_ai_advisory: bool = False
    ai_advisory_cooldown_seconds: int = Field(1800, ge=0)
    ai_advisory_on_hold: bool = False
    ai_precheck_enabled: bool = True
    ai_early_stop_enabled: bool = True
    ai_early_stop_on_degraded: bool = True
    ai_early_stop_on_hard_hold: bool = True
    enable_paper_execution: bool = False
    okx_account_sync: bool = True
    okx_read_only: bool = True
    ai_input_cost_per_million: float = Field(0.75, ge=0)
    ai_output_cost_per_million: float = Field(4.50, ge=0)
    audit_paper_tick_sample_seconds: int = Field(300, ge=0)
    audit_paper_tick_retention_days: int = Field(30, ge=1)
    audit_cleanup_interval_seconds: int = Field(3600, ge=60)
    news_provider_url: str = ""
    news_api_key: str = ""
    news_lookback_minutes: int = Field(180, ge=1, le=1440)
    news_max_items: int = Field(10, ge=1, le=50)

    @model_validator(mode="after")
    def guard_live(self):
        supported_symbols = ("BTC-USDT", "ETH-USDT", "SOL-USDT", "BNB-USDT", "XRP-USDT", "DOGE-USDT", "TRX-USDT", "AVAX-USDT", "LINK-USDT", "XAU-USDT")
        if any(symbol not in supported_symbols for symbol in self.allowed_symbols):
            raise ValueError(f"only {', '.join(supported_symbols)} spot symbols are supported")
        if self.trading_mode == TradingMode.live and not self.enable_live_trading:
            raise ValueError("live mode requires ENABLE_LIVE_TRADING=true")
        if self.trading_mode == TradingMode.live and self.okx_read_only:
            raise ValueError("live mode requires OKX_READ_ONLY=false")
        if self.trading_mode == TradingMode.live and self.okx_demo_trading:
            raise ValueError("live mode requires OKX_DEMO_TRADING=false")
        if self.trading_mode == TradingMode.live and not self.live_execution_enabled:
            raise ValueError("live mode requires LIVE_EXECUTION_ENABLED=true")
        if self.trading_mode == TradingMode.live and self.live_execution_confirmation != "I_UNDERSTAND_LIVE_TRADING_RISK":
            raise ValueError("live mode requires explicit LIVE_EXECUTION_CONFIRMATION")
        if self.target_leverage < 35:
            self.target_leverage = 35
        if self.live_max_leverage < self.target_leverage:
            self.live_max_leverage = max(50, self.target_leverage)
        if self.trading_mode == TradingMode.live and not (self.okx_api_key and self.okx_secret_key and self.okx_passphrase):
            raise ValueError("live mode requires OKX credentials")
        return self

