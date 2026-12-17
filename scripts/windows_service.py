r"""
Windows Service wrapper for the AlphaLens headless updater.

Requires pywin32:
    pip install pywin32

Usage (run as Administrator):
    python scripts\windows_service.py --install
    python scripts\windows_service.py --start
    python scripts\windows_service.py --stop
    python scripts\windows_service.py --remove

The service is configured to start automatically and runs the same 3x daily
schedule as the scheduled-task install.
"""
import os
import sys
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from loguru import logger

if sys.platform != "win32":
    print("This service wrapper is Windows-only.")
    sys.exit(1)

try:
    import win32serviceutil
    import win32service
    import win32event
    import servicemanager
except ImportError:
    print("pywin32 is required for the Windows service. Install it with: pip install pywin32")
    raise

from app.services.updater import UpdaterService


class AlphaLensUpdaterService(win32serviceutil.ServiceFramework):
    _svc_name_ = "AlphaLensUpdater"
    _svc_display_name_ = "AlphaLens Updater"
    _svc_description_ = "Updates AlphaLens stock prices, news, historical data and dividends on a schedule."
    _exe_name_ = sys.executable

    def __init__(self, args):
        win32serviceutil.ServiceFramework.__init__(self, args)
        self.hWaitStop = win32event.CreateEvent(None, 0, 0, None)
        self.updater = UpdaterService()
        self.shutdown_event = threading.Event()
        self.service_thread = None

    def SvcStop(self):
        self.ReportServiceStatus(win32service.SERVICE_STOP_PENDING)
        self.shutdown_event.set()
        win32event.SetEvent(self.hWaitStop)
        if self.service_thread and self.service_thread.is_alive():
            self.service_thread.join(timeout=30)
        # wait=False: shutdown(wait=True) can block minutes past the SCM
        # timeout on an in-flight job - Windows then kills the service as
        # hung. Jobs' own finally blocks still run on a graceful shutdown.
        self.updater.stop(wait=False)
        self.ReportServiceStatus(win32service.SERVICE_STOPPED)

    def SvcDoRun(self):
        servicemanager.LogMsg(
            servicemanager.EVENTLOG_INFORMATION_TYPE,
            servicemanager.PYS_SERVICE_STARTED,
            (self._svc_name_, "")
        )

        self.service_thread = threading.Thread(target=self._run, daemon=True)
        self.service_thread.start()

        # Wait for the SCM to tell us to stop.
        win32event.WaitForSingleObject(self.hWaitStop, win32event.INFINITE)

        # Give the updater thread a moment to shut down cleanly.
        self.shutdown_event.set()
        if self.service_thread and self.service_thread.is_alive():
            self.service_thread.join(timeout=30)

        servicemanager.LogMsg(
            servicemanager.EVENTLOG_INFORMATION_TYPE,
            servicemanager.PYS_SERVICE_STOPPED,
            (self._svc_name_, "")
        )

    def _run(self):
        # Restart the daemon on a crash instead of dying inside a service that
        # SCM still shows as Running - a dead thread used to be invisible.
        # A FRESH UpdaterService each attempt: run_forever's finally shuts the
        # scheduler down, and APScheduler cannot restart a shut-down scheduler,
        # so re-starting the same instance just crash-loops forever.
        while not self.shutdown_event.is_set():
            try:
                self.updater = UpdaterService()
                self.updater.start(mode="daemon", stop_event=self.shutdown_event)
                if self.shutdown_event.is_set():
                    break  # requested stop - don't restart
                # A clean return WITHOUT the stop event (init failure,
                # scheduler died quietly) used to end _run while SCM still
                # reported Running - a dead service masquerading as healthy.
                logger.error("Updater exited without a stop request - restarting")
                try:
                    servicemanager.LogErrorMsg(
                        "AlphaLens updater exited unexpectedly - restarting"
                    )
                except Exception:
                    pass
            except SystemExit as exc:
                logger.info(f"Updater service exiting (code {exc.code})")
                if not exc.code:
                    break
            except Exception as exc:
                logger.error(f"Updater service error: {exc}")
                try:
                    servicemanager.LogErrorMsg(f"AlphaLens updater thread crashed: {exc}")
                except Exception:
                    pass
            # Sleep a bit so a crash loop doesn't restart instantly.
            if self.shutdown_event.wait(60):
                break


if __name__ == "__main__":
    if len(sys.argv) == 1:
        servicemanager.Initialize()
        servicemanager.PrepareToHostSingle(AlphaLensUpdaterService)
        servicemanager.StartServiceCtrlDispatcher()
    else:
        win32serviceutil.HandleCommandLine(AlphaLensUpdaterService)
