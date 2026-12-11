"""ServiceContainer — owns all service instances and orchestrates initialisation.

Services are created lazily on the first API request via ``container.initialise()``.
The container is stored on ``app.container`` by the app factory and accessed from
blueprints via ``current_app.container``.

Wave initialisation (parallel where dependencies allow):

  Wave 1 (parallel): WeatherService, TrainerRoadService, RouteLibraryService
  Wave 2 (serial):   AnalysisService(weather_service=...)
  Wave 3 (parallel): CommuteService, PlannerService
"""

from src.secure_logger import SecureLogger
from src.config_schema import setting
import threading
from typing import Optional
from concurrent.futures import ThreadPoolExecutor, as_completed

from app.jobs.job_state import JobRegistry

logger = SecureLogger(__name__)


class ServiceContainer:
    """Holds all application service singletons.

    Attributes mirror the module-level globals in launch.py so that
    blueprints can access them via ``current_app.container.<name>``.
    """

    def __init__(self) -> None:
        # --- service references (populated by initialise()) ---
        self.weather_service = None
        self.trainerroad_service = None
        self.route_library_service = None
        self.analysis_service = None
        self.commute_service = None
        self.planner_service = None
        self.exploration_service = None
        # Guards lazy construction in get_exploration_service() (#572) —
        # without it, concurrent first-requests could each observe
        # exploration_service as None and construct duplicate
        # ExplorationService/CoverageTracker instances.
        self._exploration_service_lock: threading.Lock = threading.Lock()
        self.geocoding_service = None
        self.garmin_service = None
        self.chat_service = None
        self._chat_service_lock: threading.Lock = threading.Lock()
        self.cleanup_service = None
        self._cleanup_service_lock: threading.Lock = threading.Lock()
        self.match_review_service = None
        self._match_review_lock: threading.Lock = threading.Lock()
        # SettingsService is eager — constructed immediately
        from app.services.settings_service import SettingsService
        self.settings_service: SettingsService = SettingsService()

        # Shared credential/storage singletons (eager — cheap to construct,
        # used by blueprints on nearly every request)
        from pathlib import Path
        from src.json_storage import JSONStorage
        from app.credentials.intervals_creds import IntervalsCredStore
        self.storage: JSONStorage = JSONStorage()
        self.intervals_creds: IntervalsCredStore = IntervalsCredStore()
        # Exposed as container attributes (rather than hardcoded in blueprints)
        # so tests can monkeypatch them to a tmp path instead of touching real
        # user data/credentials on disk.
        self.credentials_path: Path = Path('config/credentials.json')

        # --- job state ---
        self.jobs: JobRegistry = JobRegistry()
        # The full analysis runs in its own process (#657); this reloads
        # its results into the services above when a run finishes.
        from app.jobs.analysis_process import ResultsReloader
        self.analysis_results: ResultsReloader = ResultsReloader(self)

        # The data layer (#686): activities, analysis outputs and gear, read
        # from local files and reloaded when they change. Cheap to build;
        # nothing is loaded until first use.
        from app.repository import RideRepository
        self.repository: RideRepository = RideRepository()

        self._initialised: bool = False
        # initialise() takes ~15s on the Pi with full history. Without this,
        # every request in that window (healthcheck, pi4 status probe, page
        # loads) built its own full set of services, each parsing the ~75MB
        # route caches: 3 AnalysisService loads were seen on one cold boot.
        self._init_lock: threading.Lock = threading.Lock()
        # Serialises refresh_services() (#665): a settings save, a finishing
        # analysis and a Strava callback could otherwise rebuild the same
        # service concurrently.
        self._refresh_lock: threading.Lock = threading.Lock()
        self._warmup_thread: Optional[threading.Thread] = None

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def initialise(self) -> None:
        """Initialise all services (idempotent; safe to call multiple times).

        Uses wave-parallel ThreadPoolExecutor for I/O-bound service constructors:

          Wave 1 (parallel): WeatherService, TrainerRoadService, RouteLibraryService
          Wave 2 (serial):   AnalysisService (depends on WeatherService)
          Wave 3 (parallel): CommuteService, PlannerService
        """
        if self._initialised:
            return
        with self._init_lock:
            if self._initialised:
                return
            self._initialise_services()

    @property
    def is_initialised(self) -> bool:
        return self._initialised

    def start_background_init(self) -> None:
        """Start initialise() on a daemon thread, once (#658).

        Called from gunicorn's post_worker_init hook and by /api/status, so a
        cold boot loads the caches without holding a request thread. Requests
        that need the data still call initialise() and wait on _init_lock.
        """
        if self._initialised or self._warmup_thread is not None:
            return
        with self._init_lock:
            if self._initialised or self._warmup_thread is not None:
                return
            self._warmup_thread = threading.Thread(
                target=self._warm_up, name='ServiceWarmup', daemon=True)
            self._warmup_thread.start()

    def _warm_up(self) -> None:
        try:
            self.initialise()
        except Exception as exc:  # the next request retries initialise()
            logger.error("Background service warm-up failed: %s", exc, exc_info=True)
        finally:
            if not self._initialised:
                # Let the next /api/status start another attempt rather than
                # answering "warming" forever.
                self._warmup_thread = None

    def _initialise_services(self) -> None:
        logger.info("Initializing services (wave-parallel)...")

        # Wave 1 — I/O-bound, no mutual dependencies
        with ThreadPoolExecutor(max_workers=3) as pool:
            futures = {
                pool.submit(self._init_weather): 'weather',
                pool.submit(self._init_trainerroad): 'trainerroad',
                pool.submit(self._init_route_library): 'route_library',
            }
            for f in as_completed(futures):
                name = futures[f]
                try:
                    f.result()
                except Exception as exc:
                    logger.warning("Wave-1 service '%s' failed: %s", name, exc)

        # Wave 2 — AnalysisService depends on WeatherService
        self._init_analysis()

        # Wave 3 — parallel, depend on Wave 1 + Wave 2 results
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_commute = pool.submit(self._init_commute)
            f_planner = pool.submit(self._init_planner)
            for f, name in ((f_commute, 'commute'), (f_planner, 'planner')):
                try:
                    f.result()
                except Exception as exc:
                    logger.warning("Wave-3 service '%s' failed: %s", name, exc)

        self._initialised = True
        logger.info("Services initialized successfully")
        self._resume_cleanup_if_pending()

    def refresh_services(self, *names: str) -> None:
        """Re-run init for only the named services, in place, without touching
        the other (unaffected) services or forcing a full container rebuild.

        Valid names: 'weather', 'trainerroad', 'route_library', 'analysis',
        'commute', 'planner'. Unknown names are logged and skipped.

        If the container hasn't completed its first initialise() yet, this is
        a no-op — the next request's initialise() call will build every
        service fresh anyway, so there's nothing useful to refresh early.
        """
        if not self._initialised:
            return

        dispatch = {
            'weather': self._init_weather,
            'trainerroad': self._init_trainerroad,
            'route_library': self._init_route_library,
            'analysis': self._init_analysis,
            'commute': self._init_commute,
            'planner': self._init_planner,
        }
        with self._refresh_lock:
            for name in names:
                init_fn = dispatch.get(name)
                if init_fn is None:
                    logger.warning("refresh_services: unknown service name %r", name)
                    continue
                try:
                    init_fn()
                except Exception as exc:
                    logger.error("refresh_services: failed to refresh '%s': %s", name, exc, exc_info=True)

    # ------------------------------------------------------------------
    # Private per-service init helpers
    #
    # Each builds and fully initialises its service in a local and only then
    # assigns it (#665), so a request never sees a half-initialised one —
    # e.g. a CommuteService with no route groups yet.
    # ------------------------------------------------------------------

    def _init_weather(self) -> None:
        try:
            from app.services.weather_service import WeatherService
            self.weather_service = WeatherService()
        except Exception as exc:
            logger.error("WeatherService failed to initialize: %s", exc, exc_info=True)
            self.weather_service = None

    def _init_trainerroad(self) -> None:
        try:
            from app.services.trainerroad_service import TrainerRoadService
            self.trainerroad_service = TrainerRoadService()
        except Exception as exc:
            logger.error("TrainerRoadService failed to initialize: %s", exc, exc_info=True)
            self.trainerroad_service = None

    def _init_route_library(self) -> None:
        try:
            from app.services.route_library_service import RouteLibraryService
            # Reads through the repository on every access instead of loading
            # its own copy of the route caches.
            self.route_library_service = RouteLibraryService(
                data_source=lambda: self.repository,
            )
        except Exception as exc:
            logger.error("RouteLibraryService failed to initialize: %s", exc, exc_info=True)
            self.route_library_service = None

    def _init_analysis(self) -> None:
        try:
            from app.services.analysis_service import AnalysisService
            self.analysis_service = AnalysisService(weather_service=self.weather_service)
        except Exception as exc:
            logger.error("AnalysisService failed to initialize: %s", exc, exc_info=True)
            self.analysis_service = None

    def _init_commute(self) -> None:
        try:
            from app.services.commute_service import CommuteService
            service = CommuteService(
                weather_service=self.weather_service,
                trainerroad_service=self.trainerroad_service,
                settings_service=self.settings_service,
            )
            self._load_commute_data(service)
            self.commute_service = service
        except Exception as exc:
            logger.error("CommuteService failed to initialize: %s", exc, exc_info=True)
            self.commute_service = None

    def _init_planner(self) -> None:
        try:
            from app.services.planner_service import PlannerService
            service = PlannerService(weather_service=self.weather_service)
            long_rides = self.repository.get_long_rides()
            if long_rides:
                service.initialize(long_rides)
                logger.info("PlannerService initialized with %d long rides", len(long_rides))
            self.planner_service = service
        except Exception as exc:
            logger.error("PlannerService failed to initialize: %s", exc, exc_info=True)
            self.planner_service = None

    def _load_commute_data(self, commute_service) -> None:
        """Populate a (not yet published) CommuteService from the repository."""
        from src.config_manager import ConfigManager
        config = ConfigManager.get_instance()

        analysis_status = self.repository.get_analysis_status()
        if not analysis_status.get('has_data', False):
            logger.info("No cached data available — run analysis first to enable commute recommendations")
            return

        logger.info("Loading cached analysis data...")
        try:
            route_groups = self.repository.get_route_groups()
            home_location, work_location = self.repository.get_locations()

            if home_location is None or work_location is None:
                from src.location_finder import Location
                try:
                    home_lat = config.get('location.home.latitude')
                    home_lon = config.get('location.home.longitude')
                    work_lat = config.get('location.work.latitude')
                    work_lon = config.get('location.work.longitude')
                    if None in (home_lat, home_lon, work_lat, work_lon):
                        raise ValueError("Missing location coordinates in config")
                    home_location = Location(lat=float(home_lat), lon=float(home_lon), name="Home", activity_count=0)
                    work_location = Location(lat=float(work_lat), lon=float(work_lon), name="Work", activity_count=0)
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"Invalid location coordinates in config: {exc}")

            enable_weather = setting(config, 'weather.enabled')
            commute_service.initialize(
                route_groups=route_groups,
                home_location=home_location,
                work_location=work_location,
                enable_weather=enable_weather,
            )
            logger.info("CommuteService initialized successfully")
        except ValueError as exc:
            logger.warning("Invalid route data or config; commute service will not be available: %s", exc)
        except Exception as exc:
            logger.error("Failed to initialize commute service: %s", exc, exc_info=True)

    # ------------------------------------------------------------------
    # Lazy service accessors (for services not in the main init waves)
    # ------------------------------------------------------------------

    def get_exploration_service(self):
        """Return ExplorationService, creating it on first access.

        Double-checked locking (#572): without a lock, two concurrent
        first-requests (e.g. two Explore page loads racing before anything
        has warmed this up) could both observe exploration_service as None
        and each construct their own ExplorationService/CoverageTracker
        instance — the loser's work (and its in-memory tile index state)
        would then be silently discarded. The outer None check avoids
        taking the lock on every call once the service is warm; callers
        that read the public `exploration_service` attribute directly
        (app/api/data_bp.py) are unaffected since this only changes how
        the attribute is populated the first time.
        """
        if self.exploration_service is None:
            with self._exploration_service_lock:
                if self.exploration_service is None:
                    from app.services.exploration_service import ExplorationService
                    self.exploration_service = ExplorationService(
                        activities_source=self.repository.get_activities)
                    # Load any still-valid ORS route memo entries persisted
                    # to disk by a previous process (#532) before this one
                    # started — recovers routes computed in the
                    # route_cache_ttl_seconds window before a restart/
                    # redeploy instead of cold-starting empty. initialize()
                    # previously had zero callers repo-wide (#573), so this
                    # recovery never actually ran.
                    self.exploration_service.initialize()
                    # Cold-start pre-warm (#560): kick off a background
                    # build of both zooms' tile index right away instead of
                    # waiting for the first live Explore request to pay for
                    # it synchronously. start_prewarm() is single-fire and
                    # spawns its own daemon thread, so this doesn't block
                    # the caller of get_exploration_service().
                    self.exploration_service.start_prewarm()
        return self.exploration_service

    def get_geocoding_service(self):
        """Return GeocodingService, creating it on first access."""
        if self.geocoding_service is None:
            from app.services.geocoding_service import GeocodingService
            self.geocoding_service = GeocodingService()
        return self.geocoding_service

    def get_chat_service(self):
        """Return ChatService, creating it on first access.

        Cheap to build (no data loaded up front): its tools read the shared
        activity cache and whatever analysis/route-library services the
        container holds at call time.
        """
        if self.chat_service is None:
            with self._chat_service_lock:
                if self.chat_service is None:
                    from app.services.chat_service import ChatService
                    from app.services.chat_tools import ChatTools

                    service = ChatService(ChatTools(
                        activities_source=self.repository.get_activities,
                        gear_source=self.repository.get_gear,
                        route_library_source=lambda: self.route_library_service,
                    ))
                    service.initialize()
                    self.chat_service = service
        return self.chat_service

    def get_garmin_service(self):
        """Return GarminService, creating it on first access."""
        if self.garmin_service is None:
            from app.services.garmin_service import GarminService
            self.garmin_service = GarminService()
        return self.garmin_service

    # ------------------------------------------------------------------
    # Data Cleanup (#628)
    # ------------------------------------------------------------------

    def get_cleanup_service(self):
        """Return CleanupService, creating it on first access. Its
        initialize() resumes a batch interrupted by a restart."""
        if self.cleanup_service is None:
            with self._cleanup_service_lock:
                if self.cleanup_service is None:
                    from app.services.cleanup_service import CleanupService
                    service = CleanupService(self.get_garmin_service,
                                             regroup=self.start_background_regroup)
                    service.initialize()
                    # A gunicorn recycle waits for its batch/refresh thread (#690).
                    from app.jobs.job_state import register_busy_check
                    register_busy_check(service.is_busy)
                    self.cleanup_service = service
        return self.cleanup_service

    def _resume_cleanup_if_pending(self) -> None:
        """After a restart, pick a running/paused cleanup batch back up
        without waiting for someone to open the page."""
        import json
        from app.services.cleanup_service import DATA_DIR, RUNNER_FILE
        try:
            state = json.loads((DATA_DIR / RUNNER_FILE).read_text())
        except (OSError, ValueError):
            return
        if isinstance(state, dict) and state.get('status') in ('running', 'paused'):
            try:
                self.get_cleanup_service()
            except Exception as exc:
                logger.warning("Could not resume Data Cleanup runner: %s", exc)

    def get_match_review_service(self):
        """Return MatchReviewService (#617), creating it on first access.
        Cheap: it reads through the repository, which loads lazily."""
        if self.match_review_service is None:
            with self._match_review_lock:
                if self.match_review_service is None:
                    from app.jobs import analysis_process
                    from app.services.match_review_service import MatchReviewService
                    self.match_review_service = MatchReviewService(
                        self.repository, regroup=self.start_background_regroup,
                        is_analysis_running=analysis_process.is_running)
        return self.match_review_service

    def start_background_regroup(self, reason: str = '') -> bool:
        """Re-run the (incremental) analysis, as /api/analyze does, so route
        grouping reflects a changed activity cache. It runs in its own
        process (#657); this worker reloads the results when it finishes.
        Returns False if an analysis is already running or can't start."""
        from app.jobs import analysis_process
        try:
            started = analysis_process.spawn(source=f"regroup: {reason}" if reason else 'regroup')
        except Exception as exc:
            logger.error("Could not start the regroup analysis: %s", exc, exc_info=True)
            return False
        if not started:
            logger.info("Regroup after %s skipped: an analysis is already running", reason or 'change')
        return started
