from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
        # A blank variable in .env.example (notably RIVAL_DEV_GUILD_ID=)
        # must mean "unset", not "" passed to an int field: without this,
        # pydantic-settings raises int_parsing before the bot starts.
        env_ignore_empty=True,
    )

    the_odds_api_key: SecretStr | None = Field(default=None)
    oddspapi_api_key: SecretStr | None = Field(default=None)
    oddspapi_base_url: str = Field(default="https://api.oddspapi.io")
    oddspapi_quota_reserve: int = Field(default=20, ge=0)
    oddspapi_account_cache_seconds: int = Field(default=60, ge=0)

    # Sports is OPTIONAL. Key presence must never start sports polling.
    rival_sports_background_enabled: bool = Field(default=False)
    rival_sports_archive_enabled: bool = Field(default=False)
    sportsgameodds_api_key: SecretStr | None = Field(default=None)
    sportsgameodds_base_url: str = Field(default="https://api.sportsgameodds.com/v2")
    sportsgameodds_monthly_entity_reserve: int = Field(default=250, ge=0)
    rival_current_leagues: str = Field(default="NBA,NFL")
    rival_current_bookmakers: str = Field(default="draftkings,fanduel")
    rival_current_refresh_seconds: int = Field(default=600, ge=60)
    rival_current_event_limit: int = Field(default=25, ge=1, le=100)
    rival_current_max_pages: int = Field(default=1, ge=1, le=5)

    # Slice 1 scorecard materialization (2026-11-21): when on, descriptive
    # Performance readers may serve fresh rows the rival-worker service
    # precomputes into rival_materialized_reads, falling back to the exact
    # live computation on any miss. Default off; nothing that issues,
    # settles, promotes, or admits ever reads the materialized rows.
    rival_materialized_reads: bool = Field(default=False)

    # Slice 2 proof-review move (2026-11-23): when on, the bot's perp
    # cycle no longer drives the 20-minute FamilyPromotion proof review;
    # the rival-worker service drives it on the identical slot schedule
    # and is the only writer of rival_family_promotion. Default off; the
    # flag changes which process calls evaluate(), never its semantics.
    rival_promotion_worker_driven: bool = Field(default=False)

    # Discord Components V2 pilot (2026-11-22): when on, the personal
    # price-target DM card renders as a Components V2 LayoutView carrying
    # the exact price_embed data instead of a classic embed. Default off;
    # the embed path is unchanged and remains the fallback.
    rival_components_v2_cards: bool = Field(default=False)

    rival_storage_backend: Literal["postgres", "sqlite"] = Field(default="postgres")
    rival_database_url: SecretStr | None = Field(default=None)
    rival_db_path: str = Field(default="data/rival.sqlite")
    discord_token: SecretStr | None = Field(default=None)
    rival_dev_guild_id: int | None = Field(default=None, ge=1)

    # Automatic read-only perpetual observations start on the PostgreSQL bot.
    # A failed/blocked provider cannot stop Discord or the other venue.
    rival_perp_collection_enabled: bool = Field(default=True)
    rival_perp_collection_assets: str = Field(default="BTC,ETH,SOL,XRP")
    rival_perp_collection_seconds: int = Field(default=300, ge=300, le=3600)
    rival_perp_collection_bars: int = Field(default=48, ge=2, le=48)

    # Read-only executable book snapshots (PM + Kalshi 15m) for the
    # PM-lag convergence re-measurement. Collection only; no model input.
    rival_convergence_quotes_enabled: bool = Field(default=True)
    rival_convergence_quotes_seconds: int = Field(default=30, ge=20, le=120)
    # Settlement-index recording for the fair-value pre-test (design
    # 2026-11-19): persist the settlement series themselves -- the
    # Chainlink TWAP ticks the PolyBolt client already receives, and
    # Kalshi's CF Benchmarks BRTI stream -- throttled to one row per
    # asset per interval. Collection only; no model input, no issuance.
    rival_polybolt_recorder_enabled: bool = Field(default=True)
    rival_kalshi_brti_enabled: bool = Field(default=True)
    rival_settlement_index_seconds: int = Field(default=10, ge=5, le=30)
    # Kalshi up/down forecast loop (rival_kalshi_updown issuance).
    # RETIRED 2026-12-24 on the owner's kill order (pipes audit):
    # 18,874 settled forecasts at 49.6% accuracy — a coin flip on a
    # huge sample, with no money grading. The loop no longer spawns
    # while this is off; its ledger rows stay as history. Rollback:
    # set RIVAL_KALSHI_UPDOWN_ENABLED=true and redeploy.
    rival_kalshi_updown_enabled: bool = Field(default=False)
    # Owner target-line calls (/line -> rival_owner_line_calls): the
    # owner names a line and a settle time, RivaL answers with a call
    # or an honest no-call and grades it at settle time on the
    # family's own record. Ordered by the owner 2026-12-30; default
    # on. Rollback: set RIVAL_TARGET_LINE_CALLS_ENABLED=false and
    # redeploy — the command stops answering and the grading sweep
    # stops; logged rows stay as history.
    rival_target_line_calls_enabled: bool = Field(default=True)
    # The Desk-face door for owner target-line calls (owner order
    # 2026-12-30, the second half of the /line build): the bot polls
    # the Trading Desk worker for line requests the owner submitted
    # on desk.the420lobby.com and answers them through the SAME
    # TargetLineCalls engine the /line command uses — one call path,
    # two doors, one rival_owner_line_calls record (desk rows carry
    # source='desk'). Lands dark: without the enable flag AND the
    # dedicated line secret (a Worker secret on the Desk, set apart
    # from the snapshot ingest secret) the bridge never starts.
    # Rollback: set RIVAL_TARGET_LINE_DESK_ENABLED=false and
    # redeploy — /line keeps working, the Desk form stops answering.
    rival_target_line_desk_enabled: bool = Field(default=False)
    rival_target_line_desk_url: str = Field(
        default="https://desk.the420lobby.com")
    rival_desk_line_secret: SecretStr | None = Field(default=None)
    # Advance-forecast issuance (AdvanceForecastMonitor ->
    # rival_advance_forecasts). RETIRED 2026-12-24 on the owner's
    # kill order (pipes audit): 1.09M forecasts issued, model Brier
    # worse than its own baseline, and zero deliveries ever
    # (rival_advance_deliveries has 0 rows). The perp loop's advance
    # stage no longer runs while this is off; existing rows keep
    # settling through the monitor's own settlement path being
    # equally stopped — history is preserved, production stops.
    # Rollback: set RIVAL_ADVANCE_FORECASTS_ENABLED=true and
    # redeploy.
    rival_advance_forecasts_enabled: bool = Field(default=False)
    # Forward collection for the N1 options-implied pre-test (design +
    # amendment 2026-11-19): the historical Deribit surface archive the
    # design wanted is paid-only (step 0), so the owner chose the free route
    # -- record the live Deribit options surface and the Polymarket
    # threshold/barrier markets hourly and let the sample accrue.
    # Collection only; no model input, no evaluation, no issuance.
    rival_n1_surface_enabled: bool = Field(default=True)
    rival_n1_threshold_enabled: bool = Field(default=True)
    # The exploratory Kalshi arm records forward too: its fallback was
    # the venue's free historical candlesticks archive, whose coverage
    # cutoff moves, so the live threshold markets are snapshotted on
    # the same hourly cycle from the public (unauthenticated) API.
    rival_n1_kalshi_threshold_enabled: bool = Field(default=True)
    rival_n1_collection_seconds: int = Field(default=3600, ge=600, le=21600)
    # Stock prediction-markets lane, slice 1 (2026-12-01): shadow
    # collection of Kalshi/Polymarket stock-index and single-name daily
    # markets plus Yahoo underlying levels, on the hybrid session grid.
    # Public unauthenticated reads only -- no credentials exist for this
    # lane. Collection only and silent: no issuance, no grading, no
    # Discord output. Snapshots keep 35 days via retention.AGED_TABLES.
    rival_stock_lane_enabled: bool = Field(default=True)
    rival_stock_collection_seconds: int = Field(default=60, ge=30, le=3600)
    # Slice 2: baseline/control issuance (stock-baseline-v1, DUD family
    # only, 10:00/13:00 ET windows) + venue-result grading + the
    # evaluation-only stock gate. Issuance is shadow-recorded: calls
    # are graded against the market price frozen at issuance and the
    # gate's verdict has no promotion effect anywhere.
    rival_stock_issuance_enabled: bool = Field(default=True)
    # Polymarket US Up/Down lane, slice 1 (2026-12-01): shadow
    # collection of crypto (BTC/ETH/SOL/XRP) and WTI/natural-gas
    # Up/Down markets plus Coinbase/Yahoo underlying proxies, on
    # rolling windows (no session grid). Public unauthenticated reads
    # only -- no credentials exist for this lane. Collection only and
    # silent: no issuance, no grading, no Discord output. Snapshots
    # keep 35 days via retention.AGED_TABLES.
    rival_pmus_lane_enabled: bool = Field(default=True)
    rival_pmus_collection_seconds: int = Field(default=30, ge=15, le=3600)
    # Polymarket US full-catalog recorder (record-only, 2026-12-01):
    # hourly listing sweeps snapshot the price history of every open
    # market the live PMUS lanes do NOT already cover (politics,
    # macro, culture, tech, geopolitics, sports games + futures),
    # tiered by time to end (1h / 6h / 24h / 48h) at a projected
    # ~80k rows/day (~10 MB/day, inside the owner's 50 MB/day cap),
    # plus venue-published outcome read-back once markets close.
    # No calls, no issuance, no grading, no gate, no Discord output.
    # Snapshots keep 35 days via retention.AGED_TABLES.
    rival_pmus_catalog_enabled: bool = Field(default=True)
    rival_pmus_catalog_collection_seconds: int = Field(
        default=3600, ge=900, le=86400)
    # Slice 2: baseline issuance (pmus-baseline-v1) + venue-published
    # grading + the evaluation-only PMUS gate, driven inside the PMUS
    # collection loop. Issuance is shadow-recorded: calls are graded
    # against the market price frozen at issuance and the gate's
    # verdict has no promotion effect anywhere.
    rival_pmus_issuance_enabled: bool = Field(default=True)
    # Polymarket US weather lane, slice 4 wiring (2026-12-01): the
    # weather modules (recorder / baseline calls / outcome settler /
    # evaluation-only gate) shipped unwired in the slice-4 build PR;
    # this flag spawns their one worker loop in the bot. Public
    # unauthenticated reads only (gateway + NWS) -- no credentials
    # exist for this lane. The cadence defaults to 300 s (bounds
    # 60-3600), longer than the Up/Down lane's 30 s: one weather
    # capture cycle reads ~173 markets and the recorder carries no
    # internal request pacing, so the slower loop cadence is the
    # burst control against gateway 429s. Snapshots keep 35 days via
    # retention.AGED_TABLES (registered with the recorder).
    rival_pmus_weather_enabled: bool = Field(default=True)
    rival_pmus_weather_collection_seconds: int = Field(
        default=300, ge=60, le=3600)
    # Weather baseline issuance (pmus-weather-baseline-v1) + venue-
    # published grading, driven inside the weather collection loop.
    # Issuance is shadow-recorded: calls are graded against the
    # market price frozen at issuance and the gate's verdict has no
    # promotion effect anywhere.
    rival_pmus_weather_issuance_enabled: bool = Field(default=True)
    # Polymarket US crypto price-targets lane, slice 5 wiring
    # (2026-12-01): the target modules (recorder / baseline calls /
    # outcome settler / evaluation-only gate) shipped unwired in the
    # slice-5 build PR; this flag spawns their one worker loop in
    # the bot. Public unauthenticated reads only (gateway + Deribit)
    # -- no credentials exist for this lane. The cadence defaults to
    # 3600 s (bounds 300-86400), hourly like the Deribit options
    # surface cadence the baseline calibrates from; the loop also
    # paces its per-series / per-asset captures (see the loop's
    # docstring). Snapshots keep 35 days via retention.AGED_TABLES
    # (registered with the recorder).
    rival_pmus_targets_enabled: bool = Field(default=True)
    rival_pmus_targets_collection_seconds: int = Field(
        default=3600, ge=300, le=86400)
    # Target baseline issuance (pmus-target-baseline-v1) + venue-
    # published grading, driven inside the targets collection loop.
    # Issuance is shadow-recorded: calls are graded against the
    # market price frozen at issuance and the gate's verdict has no
    # promotion effect anywhere.
    rival_pmus_targets_issuance_enabled: bool = Field(default=True)
    # Self-learning challenger (stock-learner-v1, 2026-12-01): shadow
    # issuance alongside the baseline plus online updates from the
    # baseline's venue grades. Shadow only -- no live behavior, panel
    # or gate effect. The learner can also disable itself (kill
    # switch in its own state table) independent of this flag.
    rival_stock_learner_enabled: bool = Field(default=True)
    # Call-source switch for the stock lane (2026-12-10): per
    # venue:family scopes whose serving call source is the learner
    # instead of the baseline, written "venue:family=learner,..."
    # (anything unlisted, unparsable, or not exactly "learner"
    # resolves to the baseline). Empty -- the default -- means the
    # baseline serves everywhere: exactly the pre-switch behavior,
    # and the switch machinery (stock_source) stays fully disarmed.
    # When a scope is armed, an automatic fallback flips it back to
    # the baseline if the learner's live score collapses past the
    # learner's own kill-switch line. Promotion itself is a future,
    # separate decision; this setting is the machinery, not the flip.
    rival_stock_call_source: str = Field(default="")
    # Shared, read-only websocket feeds; offload only verified quote samples
    # into forward shadow research. Never persist a database row per tick.
    rival_stream_enabled: bool = Field(default=True)
    rival_stream_shadow_seconds: int = Field(default=30, ge=10, le=60)

    # Bounded read-only historical recovery (Gate Futures only initially).
    # New data is marked by actual first_observed_at; never synthetic live PnL.
    rival_history_recovery_enabled: bool = Field(default=True)
    rival_history_recovery_seconds: int = Field(default=300, ge=300, le=21600)
    rival_history_audit_enabled: bool = Field(default=True)

    # Low-cost local research; never auto-promotes models or places orders.
    rival_shadow_learning_enabled: bool = Field(default=True)
    # Deterministic research reconciliation uses Drive and never calls the LLM.
    rival_research_loop_enabled: bool = Field(default=True)
    # Model Lab refill: review() opens a replacement design when one
    # closes. Stopped 2026-11-19 by the price-first pivot; resumed
    # 2026-11-25 on the owner's direct order (trials resume).
    # Stopped again 2026-12-08 on the owner's direct order (variation
    # freeze): the pooled short-horizon direction model measured below
    # its own historical UP-rate baseline over the latest 7-day
    # exchange sample, so no new variations open while the registered
    # late-window test finishes under its frozen rules. Experiments
    # and families already open still advance, score and close.
    # Freeze lifted 2026-12-17: its stated condition ended when the
    # late-window lane was retired on 2026-12-15, and with refill off
    # the lab roster only ever shrank -- by 2026-12-17 just 1 of 12
    # slots was still active and only 15 designs had ever been tried
    # out of 6,480 combinations per timeframe, so the lab could never
    # produce another candidate. Refill defaults ON again; the trial
    # passing bars (Route B / search_bar) are untouched.
    rival_lab_refill_enabled: bool = Field(default=True)
    # Scheduled variants: the research-loop driver opens new scheduled
    # variants as well as advancing and closing experiments already
    # open. Stopped 2026-11-19; resumed 2026-11-25 with the trials.
    # Stopped again 2026-12-08 under the same variation freeze above.
    rival_scheduled_variants_enabled: bool = Field(default=False)
    rival_shadow_eval_seconds: int = Field(default=3600, ge=900, le=21600)

    # Private bot: only these Discord user IDs (comma-separated) may use it.
    # Empty = the application's owner (or team members) from Discord.
    rival_owner_user_ids: str = Field(default="")
    # Healthchecks.io ping URL (https://hc-ping.com/<uuid>). Pinged every
    # minute after a database check; silence or /fail raises the alert.
    rival_healthchecks_ping_url: SecretStr | None = Field(default=None)
    # Operator channel for the RivaL status card (posts on change + daily).
    rival_status_channel_id: int | None = Field(default=None)

    # Official licensed Polymarket PolyBolt Chainlink TWAP (NOT free CLOB book).
    # Three CLOB credentials are used ONLY for the read-only live WS auth.
    # Never use a private wallet key or create/place any trading orders.
    rival_polybolt_enabled: bool = Field(default=True)
    # Shadow spot reference (2026-12-30): the PolyBolt spot channel
    # with the Pyth provider, recorded only -- never a settlement
    # substitute, never a strike source, no model reads it. Exists
    # because the Chainlink TWAP channel is key-gated; this stream
    # is served under the same CLOB credentials with no extra key.
    rival_polybolt_spot_enabled: bool = Field(default=True)

    # Engine rebuild S5/S6: the composed engine (Desk trigger proposes,
    # full-context learner decides, disagreements recorded as vetoes)
    # composes its shadow ledger only while ENABLED. CALLMAKER is the
    # S6 cutover: while True, the engine makes the presented
    # Polymarket calls — PROVING-labeled with its standing record
    # until the unchanged promotion gate passes — and the v3-era PM
    # issuance drops to a frozen comparator (still recorded, no
    # longer presented as the call).
    rival_composed_engine_enabled: bool = Field(default=False)
    rival_composed_engine_callmaker: bool = Field(default=False)
    # Entry-price cap (2026-12-18): while True, the composed engine
    # refuses agreements whose entry price is above $0.75, recording
    # them as capped decisions instead of agrees (pre-registered
    # shadow test 2026-12-16; its first prospective read passed all
    # four bar legs on 2026-12-18). Recording is otherwise identical;
    # turning it off restores uncapped composition exactly.
    rival_composed_entry_price_cap_enabled: bool = Field(default=False)
    # Backup-reference shadow (2026-12-23): while True, every
    # base-variant trigger fire also records a segregated shadow
    # decision computed from the SpotReference composite in place of
    # the PolyBolt TWAP reference (polymarket_composite_shadow) —
    # the would-be call the composed engine would have made on the
    # backup definition, graded on real settlements, in its own
    # table only. It writes nothing any live surface reads and
    # changes no live decision; the flag is its kill switch.
    rival_composed_shadow_enabled: bool = Field(default=True)
    # Big-gap fallback (2026-12-23, owner-approved): while the
    # PolyBolt Chainlink TWAP stream is refused — the primary read
    # dies as no_oracle_reference:stream_not_ready and the composed
    # engine can only record unavailable — composition may instead
    # write a LIVE agree from the composite shadow's recorded
    # recomputation of the same fire, but only when that
    # recomputation agrees AND its fired gap exceeds
    # BIGGAP_FALLBACK_MIN_GAP_BP (25 bp, above the composite's worst
    # measured deviation from the index). The decision is written
    # once, in the composed ledger, in its final form, carrying the
    # composite_fallback_biggap marker at the head of its
    # state_detail so fallback calls stay separable from
    # primary-fired calls forever. Turning it off restores
    # primary-only composition exactly; it can never trigger while
    # the primary stream is up.
    rival_composed_biggap_fallback_enabled: bool = Field(default=True)
    # Composite-primary mode (2026-12-24, owner-ordered): while
    # True, the composite shadow is the composed engine's caller
    # of record for exactly as long as the PolyBolt TWAP stream
    # stays refused: in the no_oracle_reference:stream_not_ready
    # state, ANY composite-shadow agreement for the fire — at any
    # fired gap, no minimum — is written once as the live agree,
    # carrying the composite_primary marker at the head of its
    # state_detail so the set stays separable from primary-fired
    # and big-gap-fallback calls forever. The big-gap fallback is
    # subsumed while this is on (its >25 bp agreements are a
    # subset); with this off and the fallback on, behaviour is
    # exactly the big-gap fallback; with both off, primary-only
    # composition exactly. The mode can only engage on the
    # stream-refusal state, so a returning primary stream takes
    # over automatically. The entry-price cap needs no second
    # enforcement here: the shadow's own decide runs under the
    # same cap flag and records an over-cap agreement as capped,
    # never agree, so it can never carry a call in this mode.
    rival_composed_composite_primary_enabled: bool = Field(default=True)
    # Near-tie refusal (2026-12-24, owner-ordered): the minimum
    # fired gap, in basis points, a composite-primary promotion
    # must clear. A composite-shadow agreement whose |gap| is
    # under this line is NOT written as a live call: the composed
    # row stays unavailable, carrying the
    # composite_primary_refused_neartie marker at the head of its
    # state_detail and the refused gap in its evidence, so the
    # refusal set stays countable and separable forever while the
    # shadow keeps grading the would-be call. Measured basis: the
    # free-price record's sub-3 bp calls went 15-for-30 at
    # -7.50c/call in the first read and 48 calls at -2.97c/call
    # pooled, against +7.79c/call at or above 3 bp; the refusal
    # applies ONLY to composite-primary promotions — the official
    # path's own small-gap calls were its biggest profit band on
    # volume and are untouched, and the big-gap fallback (25 bp
    # line) is untouched. 0 (or negative, or non-finite) disables
    # the refusal: any-gap composite-primary behaviour exactly.
    rival_composed_composite_primary_min_gap_bp: float = Field(
        default=3.0)
    # Composite-TWAP sampler (2026-12-24): while enabled, a standing
    # loop samples the production SpotReference composite through
    # its own access path (snapshots + combine, uncached) every
    # 2 s per asset and records the composite price, its venue set
    # and every venue's book price/age to a container-local SQLite
    # staging file (polymarket_composite_twap_sampler). The file is
    # measurement infrastructure only: an off-box collector pulls
    # it into the research store where the samples are scored
    # against Gamma strikes (the deciding measurement for whether
    # a book-sampled composite-TWAP can serve as the primary
    # reference). It writes nothing any live surface reads, feeds
    # no decision, and the flag is its kill switch — off, the loop
    # is never spawned and the file is never touched.
    rival_composite_twap_sampler_enabled: bool = Field(default=True)
    # Trade-flow shadow test (pre-registered 2026-12-24,
    # rival-trade-flow-test-preregistration-20261224): while
    # True, a segregated tagger (polymarket_shadow_flow) tags
    # every new composite shadow decision with the signed dollar
    # trade flow of the 60 s before it (Polymarket data API v2
    # tape) and the CLOB best asks for both tokens captured live
    # seconds after the decision, into its own table only. It
    # writes nothing any live surface reads, feeds no decision,
    # and the flag is its kill switch — off, the tagger is never
    # constructed, never spawned, and no tag row is written; the
    # shadow's own recording is untouched by it.
    rival_shadow_flow_tagger_enabled: bool = Field(default=True)
    # RivaL v2 caller — SHADOW challenger (pre-registered
    # 2026-12-25, rival-v2-caller-preregistration-20261225): while
    # True, a segregated shadow caller (polymarket_v2_shadow)
    # decides once per window per scope off the trailing 60 s
    # average of the composite (the TWAP sampler's stream), under
    # its frozen fire rule (3 bp near-tie floor, $0.75 entry cap,
    # +2c fee hurdle), into its own table only, graded against the
    # venue outcome table. It places no live calls, sends no DMs,
    # and feeds no live decision; takeover is governed by the
    # tournament law, not by this flag. Default OFF — the flag is
    # its kill switch: off, the caller is never constructed, never
    # spawned, and writes nothing.
    rival_v2_shadow_enabled: bool = Field(default=False)
    # RivaL v3 learner (pre-registered 2026-12-27): the
    # continuously-learning shadow challenger — decides at
    # open+120 s on BTC/ETH/SOL/XRP x 5m/15m from the composite
    # gap, Kalshi's overlapping price, and the market's own
    # price, into its own tables only (decisions + the parameter
    # row the daily refit updates). No live calls, no DMs, no
    # live surface reads it; takeover is governed by the
    # preregistration's tournament bar, not by this flag.
    # Default OFF — the flag is its kill switch: off, the
    # learner is never constructed, never spawned, and writes
    # nothing.
    rival_v3_learner_enabled: bool = Field(default=False)
    # Composite wide-blend sampler (2026-12-24): while enabled, a
    # standing loop samples the top-of-book mid of the venues the
    # production composite does NOT use — Kraken, OKX, Binance US
    # and Bitfinex books for all assets — every 2 s into a SEPARATE
    # container-local staging file
    # (polymarket_composite_wide_sampler), so an off-box scorer can
    # measure whether a wider blend's trailing-60 s TWAP tracks
    # Gamma strikes better than the current three-venue composite.
    # Measurement only, default OFF: it imports nothing from the
    # production reference or the first sampler, adds no requests
    # to Coinbase/Bitstamp/Gemini, writes nothing any live surface
    # reads, and the flag is its kill switch — off, the loop is
    # never spawned and its file is never touched.
    rival_composite_twap_wide_sampler_enabled: bool = Field(
        default=False)
    # Fire-offset test (pre-registered 2026-12-24,
    # rival-fire-offset-test-preregistration-20261223): while True,
    # the composite shadow also records the fires of the three
    # non-base offset lanes (+30s/+60s/+180s earliest-fire trigger
    # variants) alongside the +120s base control, each under its
    # own trigger-model identity in the shadow's table, graded on
    # real settlements by the shadow's lane summary. The +30s
    # variant is evaluated in-bot only while this flag is on.
    # Turning it off stops all offset-lane recording and restores
    # the base-only shadow exactly; no live decision reads any
    # lane's rows (the big-gap fallback consults the base model's
    # rows only). The flag is the test's kill switch.
    rival_composed_offset_lanes_enabled: bool = Field(default=True)
    # Composed-call DM signals (2026-12-24, owner-ordered): while
    # True, the Auto-Hunt polymarket tier's DMs carry the composed
    # engine's own calls — each new agree in the composed ledger
    # (primary, composite_primary, or composite_fallback_biggap) is
    # delivered once per opted-in subscriber through the hunt
    # store's existing claim/finish exactly-once machinery, daily
    # caps and per-user preferences. This replaces the retired
    # notice-scan DM source (live market notices with no engine
    # direction); the notice reader still serves the panels and
    # boards, it is simply no longer a DM source. The bot wires
    # this flag ANDed with rival_composed_engine_callmaker: the
    # DMs present the engine's calls only while the engine is the
    # presented call-maker. Turning it off stops call DMs exactly;
    # the forecast/research alert tiers stay under their own
    # retired alerts_enabled gate, untouched by this flag.
    rival_composed_call_dm_enabled: bool = Field(default=True)
    # Price-target call DM signals (2026-12-24, owner-ordered):
    # while True, the Auto-Hunt polymarket tier's DMs ALSO carry
    # the PMUS price-target family's own calls — each new call in
    # the target issuance ledger (pmus-target-baseline-v1 only;
    # the killed up/down and weather families write other ledgers
    # and never DM) is delivered once per opted-in subscriber
    # through the same claim/finish exactly-once machinery,
    # preferences and the SHARED polymarket daily cap. This flag
    # is independent of rival_composed_call_dm_enabled so target
    # DMs can be stopped without touching window-call DMs. The
    # bot wires it ANDed with rival_pmus_targets_enabled and
    # rival_pmus_targets_issuance_enabled: the DMs present the
    # family's calls only while the lane is live and issuing.
    rival_target_call_dm_enabled: bool = Field(default=True)

    # Workstream G stack sampler (2026-12-17): env-gated, OFF by
    # default. While enabled, the bot samples thread and task stacks
    # for ONE bounded window (max_samples captures, then it stops for
    # the life of the process) and records the aggregate under the
    # 'stack_sampler' runtime-diagnostics component. Diagnostic only;
    # never spawned while off, never on the decision path.
    rival_stack_sampler_enabled: bool = Field(default=False)
    rival_stack_sampler_interval_seconds: int = Field(default=10, ge=2, le=120)
    rival_stack_sampler_max_samples: int = Field(default=60, ge=5, le=600)
    polymarket_clob_api_key: SecretStr | None = Field(default=None)
    polymarket_clob_api_secret: SecretStr | None = Field(default=None)
    polymarket_clob_api_passphrase: SecretStr | None = Field(default=None)
    # Chainlink Data Streams key (the value the Chainlink app labels
    # "Username"), from CHAINLINK_API_KEY. Sent as chainlink_api_key in
    # the PolyBolt auth frame so Chainlink-served TWAP subscriptions
    # are admitted (venue requirement since 2026-11-30). Read-only
    # feed auth only; never logged.
    chainlink_api_key: SecretStr | None = Field(default=None)

    # Kalshi API credentials (key id + RSA private key PEM), used ONLY to
    # authenticate the read-only BRTI index websocket. No order actions.
    kalshi_api_key_id: SecretStr | None = Field(default=None)
    kalshi_api_private_key: SecretStr | None = Field(default=None)

    rival_drive_root_folder_id: str | None = Field(default=None)
    rival_drive_history_folder_id: str | None = Field(default=None)
    rival_drive_manifests_folder_id: str | None = Field(default=None)
    rival_drive_models_folder_id: str | None = Field(default=None)
    rival_drive_predictions_folder_id: str | None = Field(default=None)
    rival_drive_backups_folder_id: str | None = Field(default=None)
    rival_drive_reports_folder_id: str | None = Field(default=None)
    rival_drive_staging_folder_id: str | None = Field(default=None)

    rival_drive_oauth_client_id: str | None = Field(default=None)
    rival_drive_oauth_client_secret: SecretStr | None = Field(default=None)
    rival_drive_oauth_refresh_token: SecretStr | None = Field(default=None)
    rival_archive_autostart_when_configured: bool = Field(default=True)
    rival_archive_enabled: bool = Field(default=False)
    rival_archive_local_dir: str = Field(default="data/archive-staging")
    rival_archive_closed_state_minutes: int = Field(default=60, ge=10)
    rival_archive_batch_rows: int = Field(default=25_000, ge=100, le=250_000)
    rival_archive_chunk_mib: int = Field(default=8, ge=1, le=64)
    rival_archive_run_seconds: int = Field(default=3600, ge=300)
    rival_archive_max_batches: int = Field(default=4, ge=1, le=24)

    # Separate opt-in for old 5-minute perpetual candles, using the SAME
    # private Drive root and existing hourly archive loop. Copy-only.
    rival_perp_archive_enabled: bool = Field(default=False)
    rival_perp_archive_keep_hot_days: int = Field(default=14, ge=7, le=365)
    rival_perp_archive_batch_rows: int = Field(default=1000, ge=1, le=5000)
    rival_perp_archive_max_batches: int = Field(default=2, ge=1, le=4)
