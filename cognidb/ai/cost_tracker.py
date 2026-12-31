"""Cost tracking for LLM usage."""

from __future__ import annotations

import json
import logging
import os
import threading
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


class CostTracker:
    """
    Tracks LLM usage and costs.
    
    Features:
    - Token usage tracking
    - Cost calculation and limits
    - Daily/monthly aggregation
    - Persistent storage
    """
    
    def __init__(self, 
                 max_daily_cost: float = 100.0,
                 storage_path: str | None = None):
        """
        Initialize cost tracker.
        
        Args:
            max_daily_cost: Maximum allowed daily cost
            storage_path: Path to store usage data
        """
        self.max_daily_cost = max_daily_cost
        self.storage_path = storage_path or str(
            Path.home() / '.cognidb' / 'usage.json'
        )
        
        self._lock = threading.Lock()

        # Usage data structure
        self.usage_data: defaultdict[str, Any] = defaultdict(lambda: {
            'requests': 0,
            'tokens': {'prompt': 0, 'completion': 0, 'total': 0},
            'cost': 0.0,
            'models': defaultdict(int)
        })
        
        # Load existing data
        self._load_usage_data()
    
    def track_usage(self, 
                   cost: float,
                   token_usage: dict[str, int],
                   model: str | None = None) -> None:
        """
        Track usage for a request.
        
        Args:
            cost: Cost of the request
            token_usage: Token usage statistics
            model: Model used
        """
        today = datetime.now().strftime('%Y-%m-%d')
        
        with self._lock:
            day = self.usage_data[today]
            day['requests'] += 1
            day['cost'] += cost
            day['tokens']['prompt'] += token_usage.get('prompt_tokens', 0)
            day['tokens']['completion'] += token_usage.get('completion_tokens', 0)
            day['tokens']['total'] += token_usage.get('total_tokens', 0)
            if model:
                day['models'][model] += 1
            self._save_usage_data()

    def get_request_count(self, date: str | None = None) -> int:
        """Number of model requests on a day (default: today)."""
        date = date or datetime.now().strftime('%Y-%m-%d')
        return self.usage_data.get(date, {}).get('requests', 0)
    
    def get_daily_cost(self, date: str | None = None) -> float:
        """
        Get cost for a specific day.
        
        Args:
            date: Date in YYYY-MM-DD format (default: today)
            
        Returns:
            Daily cost
        """
        if date is None:
            date = datetime.now().strftime('%Y-%m-%d')
        
        return self.usage_data.get(date, {}).get('cost', 0.0)
    
    def get_monthly_cost(self, year: int, month: int) -> float:
        """
        Get cost for a specific month.
        
        Args:
            year: Year
            month: Month (1-12)
            
        Returns:
            Monthly cost
        """
        total_cost = 0.0
        month_str = f"{year:04d}-{month:02d}"
        
        for date, data in self.usage_data.items():
            if date.startswith(month_str):
                total_cost += data.get('cost', 0.0)
        
        return total_cost
    
    def get_total_cost(self) -> float:
        """Get total cost across all time."""
        return sum(data.get('cost', 0.0) for data in self.usage_data.values())
    
    def get_token_usage(self, date: str | None = None) -> dict[str, int]:
        """
        Get token usage for a specific day.
        
        Args:
            date: Date in YYYY-MM-DD format (default: today)
            
        Returns:
            Token usage statistics
        """
        if date is None:
            date = datetime.now().strftime('%Y-%m-%d')
        
        return self.usage_data.get(date, {}).get('tokens', {
            'prompt': 0,
            'completion': 0,
            'total': 0
        })
    
    def is_limit_exceeded(self, date: str | None = None) -> bool:
        """
        Check if daily cost limit is exceeded.
        
        Args:
            date: Date to check (default: today)
            
        Returns:
            True if limit exceeded
        """
        daily_cost = self.get_daily_cost(date)
        return daily_cost >= self.max_daily_cost
    
    def get_remaining_budget(self, date: str | None = None) -> float:
        """
        Get remaining budget for the day.
        
        Args:
            date: Date to check (default: today)
            
        Returns:
            Remaining budget
        """
        daily_cost = self.get_daily_cost(date)
        return max(0, self.max_daily_cost - daily_cost)
    
    def get_usage_summary(self, days: int = 7) -> dict[str, Any]:
        """
        Get usage summary for recent days.
        
        Args:
            days: Number of days to include
            
        Returns:
            Usage summary
        """
        end_date = datetime.now()
        start_date = end_date - timedelta(days=days-1)
        
        summary: dict[str, Any] = {
            'period': f"{start_date.strftime('%Y-%m-%d')} to {end_date.strftime('%Y-%m-%d')}",
            'total_cost': 0.0,
            'total_requests': 0,
            'total_tokens': 0,
            'daily_breakdown': [],
            'model_usage': defaultdict(int)
        }
        
        current_date = start_date
        while current_date <= end_date:
            date_str = current_date.strftime('%Y-%m-%d')
            if date_str in self.usage_data:
                data = self.usage_data[date_str]
                summary['total_cost'] += data['cost']
                summary['total_requests'] += data['requests']
                summary['total_tokens'] += data['tokens']['total']
                
                summary['daily_breakdown'].append({
                    'date': date_str,
                    'cost': data['cost'],
                    'requests': data['requests'],
                    'tokens': data['tokens']['total']
                })
                
                for model, count in data['models'].items():
                    summary['model_usage'][model] += count
            
            current_date += timedelta(days=1)
        
        summary['model_usage'] = dict(summary['model_usage'])
        summary['average_daily_cost'] = summary['total_cost'] / days
        summary['average_cost_per_request'] = (
            summary['total_cost'] / summary['total_requests'] 
            if summary['total_requests'] > 0 else 0
        )
        
        return summary
    
    def cleanup_old_data(self, days_to_keep: int = 90) -> None:
        """
        Remove usage data older than specified days.
        
        Args:
            days_to_keep: Number of days of data to keep
        """
        cutoff_date = datetime.now() - timedelta(days=days_to_keep)
        cutoff_str = cutoff_date.strftime('%Y-%m-%d')
        
        dates_to_remove = [
            date for date in self.usage_data.keys()
            if date < cutoff_str
        ]
        
        for date in dates_to_remove:
            del self.usage_data[date]
        
        if dates_to_remove:
            self._save_usage_data()
    
    def export_usage_report(self, 
                          start_date: str,
                          end_date: str,
                          format: str = 'json') -> str:
        """
        Export usage report for date range.
        
        Args:
            start_date: Start date (YYYY-MM-DD)
            end_date: End date (YYYY-MM-DD)
            format: Export format (json, csv)
            
        Returns:
            Formatted report
        """
        report_data = []
        
        current = datetime.strptime(start_date, '%Y-%m-%d')
        end = datetime.strptime(end_date, '%Y-%m-%d')
        
        while current <= end:
            date_str = current.strftime('%Y-%m-%d')
            if date_str in self.usage_data:
                data = self.usage_data[date_str]
                report_data.append({
                    'date': date_str,
                    'requests': data['requests'],
                    'cost': data['cost'],
                    'prompt_tokens': data['tokens']['prompt'],
                    'completion_tokens': data['tokens']['completion'],
                    'total_tokens': data['tokens']['total'],
                    'models': dict(data['models'])
                })
            current += timedelta(days=1)
        
        if format == 'json':
            return json.dumps(report_data, indent=2)
        elif format == 'csv':
            import csv
            import io
            
            output = io.StringIO()
            if report_data:
                writer = csv.DictWriter(
                    output,
                    fieldnames=['date', 'requests', 'cost', 'prompt_tokens', 
                              'completion_tokens', 'total_tokens']
                )
                writer.writeheader()
                for row in report_data:
                    # Flatten models field
                    row_copy = row.copy()
                    del row_copy['models']
                    writer.writerow(row_copy)
            
            return output.getvalue()
        else:
            raise ValueError(f"Unsupported format: {format}")
    
    def _load_usage_data(self) -> None:
        """Load usage data from storage."""
        path = Path(self.storage_path)
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
            loaded = {
                date: {
                    'requests': int(usage['requests']),
                    'tokens': {
                        k: int(usage['tokens'][k]) for k in ('prompt', 'completion', 'total')
                    },
                    'cost': float(usage['cost']),
                    'models': defaultdict(int, usage.get('models', {})),
                }
                for date, usage in data.items()
            }
        except FileNotFoundError:
            return
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            # Say so: starting from zero also resets today's spending limit.
            logger.warning("Ignoring unreadable usage file %s: %s", path, e)
            return
        self.usage_data.update(loaded)
    
    def _save_usage_data(self) -> None:
        """Save usage data, replacing the file in one step so a crash cannot corrupt it."""
        path = Path(self.storage_path)
        temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary.touch(mode=0o600)
            temporary.write_text(json.dumps(self.usage_data, indent=2), encoding='utf-8')
            temporary.replace(path)
        except OSError as e:
            # Tracking must not fail the caller's request
            logger.warning("Could not save usage data to %s: %s", path, e)
