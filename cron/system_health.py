#!/usr/bin/env python3
"""
System Health Check Cron Job
Replaces APScheduler job for Smart Static architecture.

Run via cron: every other hour (cron/crontab.template).

Logs one line when everything is healthy and the full detail only when it
isn't (#691): it used to write a dozen lines every run, mostly other
modules' init banners, and the log had grown to 3.6 MB.
"""

import os
import sys
import logging
import shutil
from pathlib import Path
from datetime import datetime

# Add project root to path
project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

from src.json_storage import JSONStorage
from src.config_manager import ConfigManager
from src.logging_config import PIISanitizingFilter
from src.ntfy_notifier import NtfyNotifier
from src.secure_logger import SecureLogger

# Configure logging
log_dir = project_root / 'logs'
log_dir.mkdir(exist_ok=True)

# WARNING for everything but this script: the storage/config modules log an
# INFO banner each time they start, which made up most of this log.
logging.basicConfig(
    level=logging.WARNING,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler(log_dir / 'cron_system_health.log'),
        logging.StreamHandler()
    ]
)
# basicConfig handlers bypass setup_logging(), so sanitize at the handler here
for _handler in logging.getLogger().handlers:
    _handler.addFilter(PIISanitizingFilter())
logging.getLogger(__name__).setLevel(logging.INFO)
logger = SecureLogger(__name__)

# RSS + swap a gunicorn worker may hold before the check warns (#690/#691).
# Derived, not a guess: the container's 1536 MB cap minus the nightly
# analysis process's ~940 MB peak (#657). Past it, the nightly run no longer
# fits beside the worker. Measured on pi4 2026-12-01: the worker sits at
# ~504 MB with its caches loaded (it used to creep past 1.2 GB). If the
# warning fires routinely, the worker is growing faster than the daily
# max_requests recycle, which is the regression this check is for.
DEFAULT_WORKER_MEMORY_BUDGET_MB = 600


def check_disk_space():
    """Check available disk space."""
    try:
        usage = shutil.disk_usage(project_root)
        free_gb = usage.free / (1024 ** 3)
        total_gb = usage.total / (1024 ** 3)
        percent_used = (usage.used / usage.total) * 100
        
        return {
            'status': 'healthy' if percent_used < 90 else 'warning',
            'free_gb': round(free_gb, 2),
            'total_gb': round(total_gb, 2),
            'percent_used': round(percent_used, 1)
        }
    except Exception as e:
        logger.error(f"Failed to check disk space: {e}")
        return {'status': 'error', 'error': str(e)}


def check_cache_files():
    """Check cache file accessibility."""
    try:
        cache_dir = project_root / 'cache'
        if not cache_dir.exists():
            return {'status': 'warning', 'message': 'Cache directory not found'}
        
        cache_files = list(cache_dir.glob('*.json'))
        return {
            'status': 'healthy',
            'file_count': len(cache_files),
            'total_size_mb': round(sum(f.stat().st_size for f in cache_files) / (1024 * 1024), 2)
        }
    except Exception as e:
        logger.error(f"Failed to check cache files: {e}")
        return {'status': 'error', 'error': str(e)}


def check_last_analysis():
    """Check when last analysis was run."""
    try:
        storage = JSONStorage()
        status = storage.read('status.json', default={})
        last_analysis = status.get('last_analysis')
        
        if not last_analysis:
            return {'status': 'warning', 'message': 'No analysis run yet'}
        
        last_time = datetime.fromisoformat(last_analysis)
        age_hours = (datetime.now() - last_time).total_seconds() / 3600
        
        return {
            'status': 'healthy' if age_hours < 48 else 'warning',
            'last_run': last_analysis,
            'age_hours': round(age_hours, 1)
        }
    except Exception as e:
        logger.error(f"Failed to check last analysis: {e}")
        return {'status': 'error', 'error': str(e)}


def check_api_status():
    """Check if API is accessible."""
    try:
        import requests
        response = requests.get('http://localhost:8083/api/status', timeout=5)
        
        if response.status_code == 200:
            return {'status': 'healthy', 'response_time_ms': response.elapsed.total_seconds() * 1000}
        else:
            return {'status': 'warning', 'http_status': response.status_code}
    except Exception as e:
        # API might not be running, which is OK for cron-based architecture
        return {'status': 'info', 'message': 'API not running (expected for cron mode)'}


def _proc_status_kb(proc_root: str, pid: str) -> dict:
    """VmRSS/VmSwap (kB) and PPid from /proc/<pid>/status."""
    fields = {}
    with open(f'{proc_root}/{pid}/status') as f:
        for line in f:
            key, _, value = line.partition(':')
            if key in ('VmRSS', 'VmSwap', 'PPid'):
                fields[key] = int(value.split()[0])
    return fields


def _read_cgroup_mb(name: str, cgroup_root: str = '/sys/fs/cgroup'):
    """A cgroup v2 memory file of this container, in MB (None if unavailable)."""
    try:
        raw = Path(cgroup_root, name).read_text().strip()
    except OSError:
        return None
    return None if raw == 'max' else round(int(raw) / (1024 * 1024))


def check_memory(budget_mb: int = DEFAULT_WORKER_MEMORY_BUDGET_MB,
                 proc_root: str = '/proc', cgroup_root: str = '/sys/fs/cgroup'):
    """Memory held by the app's processes (#691).

    Runs inside the container (podman exec), so /proc shows only its
    processes and /sys/fs/cgroup is the container's own cgroup. Warns when
    a gunicorn worker holds more than *budget_mb* of RSS + swap, so a #690
    regression shows up here rather than as other apps on the Pi failing.
    """
    try:
        try:
            entries = os.listdir(proc_root)
        except OSError:
            entries = []
        procs = {}
        for entry in entries:
            if not entry.isdigit():
                continue
            try:
                with open(f'{proc_root}/{entry}/cmdline', 'rb') as f:
                    cmdline = f.read().replace(b'\0', b' ').decode(errors='replace')
                if 'gunicorn' in cmdline:
                    role = 'gunicorn'
                elif 'app.jobs.analysis_process' in cmdline or 'daily_analysis.py' in cmdline:
                    role = 'analysis'
                else:
                    continue
                procs[entry] = {'role': role, **_proc_status_kb(proc_root, entry)}
            except (OSError, ValueError):
                continue  # exited while we looked

        gunicorn_pids = {pid for pid, p in procs.items() if p['role'] == 'gunicorn'}
        if not gunicorn_pids:
            return {'status': 'info', 'message': 'No gunicorn process found (not in the app container?)'}

        processes = []
        for pid, p in sorted(procs.items(), key=lambda item: int(item[0])):
            role = p['role']
            if role == 'gunicorn':
                # The master's children are the workers.
                role = 'worker' if str(p.get('PPid')) in gunicorn_pids else 'master'
            rss_mb = round(p.get('VmRSS', 0) / 1024)
            swap_mb = round(p.get('VmSwap', 0) / 1024)
            processes.append({'pid': int(pid), 'role': role, 'rss_mb': rss_mb,
                              'swap_mb': swap_mb, 'total_mb': rss_mb + swap_mb})

        over = [p for p in processes if p['role'] == 'worker' and p['total_mb'] > budget_mb]
        result = {
            'status': 'warning' if over else 'healthy',
            'worker_budget_mb': budget_mb,
            'processes': processes,
            'container': {
                'memory_mb': _read_cgroup_mb('memory.current', cgroup_root),
                'memory_max_mb': _read_cgroup_mb('memory.max', cgroup_root),
                'swap_mb': _read_cgroup_mb('memory.swap.current', cgroup_root),
                'swap_max_mb': _read_cgroup_mb('memory.swap.max', cgroup_root),
            },
        }
        if over:
            worst = max(over, key=lambda p: p['total_mb'])
            result['message'] = (f"gunicorn worker pid {worst['pid']} holds {worst['rss_mb']} MB RSS "
                                 f"+ {worst['swap_mb']} MB swap, over the {budget_mb} MB budget")
        return result
    except Exception as e:
        logger.error(f"Failed to check memory: {e}")
        return {'status': 'error', 'error': str(e)}


def _summary(checks: dict) -> str:
    """The one-line summary a healthy run logs."""
    parts = []
    disk = checks.get('disk_space', {})
    if 'percent_used' in disk:
        parts.append(f"disk {disk['percent_used']}% used")
    analysis = checks.get('last_analysis', {})
    if 'age_hours' in analysis:
        parts.append(f"last analysis {analysis['age_hours']}h ago")
    memory = checks.get('memory', {})
    for proc in memory.get('processes', []):
        if proc['role'] in ('worker', 'analysis'):
            parts.append(f"{proc['role']} {proc['rss_mb']} MB RSS + {proc['swap_mb']} MB swap")
    swap = (memory.get('container') or {}).get('swap_mb')
    if swap is not None:
        parts.append(f"container swap {swap} MB")
    return ', '.join(parts)


def _memory_budget_mb(config) -> int:
    try:
        return int(os.getenv('WORKER_MEMORY_BUDGET_MB')
                   or (config.get('monitoring.worker_memory_budget_mb') if config else None)
                   or DEFAULT_WORKER_MEMORY_BUDGET_MB)
    except (TypeError, ValueError):
        return DEFAULT_WORKER_MEMORY_BUDGET_MB


def main():
    """Run system health checks."""
    start_time = datetime.now()
    storage = JSONStorage()
    
    # Initialize notifier
    config = None
    try:
        config = ConfigManager.get_instance()
        notifier = NtfyNotifier(config.get('notifications.ntfy'))
    except Exception as e:
        logger.warning(f"Failed to initialize notifier: {e}")
        notifier = None
    
    try:
        # Run all health checks
        checks = {
            'disk_space': check_disk_space(),
            'cache_files': check_cache_files(),
            'last_analysis': check_last_analysis(),
            'api_status': check_api_status(),
            'memory': check_memory(_memory_budget_mb(config)),
        }
        
        # Send notifications for specific issues
        if notifier:
            # Disk space alerts
            disk_check = checks['disk_space']
            if disk_check['status'] == 'warning' and 'percent_used' in disk_check:
                if disk_check['percent_used'] >= 90:
                    notifier.send_disk_space_critical(
                        disk_check['percent_used'],
                        disk_check['free_gb']
                    )
                elif disk_check['percent_used'] >= 80:
                    notifier.send_disk_space_warning(
                        disk_check['percent_used'],
                        disk_check['free_gb']
                    )
            
            # Stale data alert
            analysis_check = checks['last_analysis']
            if analysis_check['status'] == 'warning' and 'age_hours' in analysis_check:
                if analysis_check['age_hours'] >= 36:
                    notifier.send_stale_data_alert(analysis_check['age_hours'])
            
            # Cache corruption alert
            cache_check = checks['cache_files']
            if cache_check['status'] == 'error' and 'error' in cache_check:
                notifier.send_cache_corruption_alert(cache_check['error'])
            
            # API unresponsive alert
            api_check = checks['api_status']
            if api_check['status'] == 'warning' and api_check.get('http_status', 200) >= 500:
                notifier.send_api_unresponsive_alert()

            # Worker memory over budget (#690/#691); throttled per alert_key
            memory_check = checks['memory']
            if memory_check['status'] == 'warning' and 'message' in memory_check:
                notifier.send_warning('Ride Optimizer worker memory', memory_check['message'],
                                      tags=['warning', 'memory'], alert_key='worker_memory')
        
        # Determine overall status
        statuses = [check['status'] for check in checks.values()]
        if 'error' in statuses:
            overall_status = 'unhealthy'
        elif 'warning' in statuses:
            overall_status = 'degraded'
        else:
            overall_status = 'healthy'
        
        # Record health check
        health_record = {
            'timestamp': datetime.now().isoformat(),
            'overall_status': overall_status,
            'checks': checks,
            'duration_seconds': (datetime.now() - start_time).total_seconds()
        }
        
        # Save health status
        storage.write('health_status.json', health_record)
        
        # Record job execution
        job_record = {
            'job_type': 'system_health',
            'status': 'completed',
            'started_at': start_time.isoformat(),
            'completed_at': datetime.now().isoformat(),
            'duration_seconds': health_record['duration_seconds'],
            'result': {
                'overall_status': overall_status,
                'checks_run': len(checks)
            }
        }
        
        # Save job history
        history = storage.read('job_history.json', default={'jobs': []})
        history['jobs'].append(job_record)
        history['jobs'] = history['jobs'][-100:]
        storage.write('job_history.json', history)
        
        if overall_status == 'healthy':
            logger.info(f"Health check: healthy ({_summary(checks)})")
        else:
            logger.warning(f"Health check: {overall_status}")
            for check_name, check_result in checks.items():
                logger.warning(f"  {check_name}: {check_result}")
        
        return 0 if overall_status == 'healthy' else 1
        
    except Exception as e:
        logger.error(f"Health check failed: {e}", exc_info=True)
        
        # Send cron failure notification
        if notifier:
            notifier.send_cron_failure_alert('system_health', str(e))
        
        return 1


if __name__ == '__main__':
    sys.exit(main())

