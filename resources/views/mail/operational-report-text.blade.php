Save It Operational Report
{{ $report['period'] }} · {{ $report['status'] }}
{{ $report['period_start'] }} – {{ $report['period_end'] }} ({{ $report['timezone'] }}, hourly aggregate boundaries)
Generated {{ $report['generated'] }}

Recorded operations: {{ $report['total'] }}
Successes: {{ $report['success'] }} | Errors: {{ $report['errors_count'] }} | Success rate: {{ $report['success_rate'] }}
Analyses: {{ $report['analyses'] }} | Downloads: {{ $report['downloads'] }}
Share preparations: {{ $report['share_preparations'] }} | Rate-limit hits: {{ $report['rate_limits'] }}
Operations are not unique visitors or total HTTP requests. Controlled errors are not an uptime measurement.

Providers:
@forelse($report['providers'] as $item)
{{ $item['label'] }}: {{ $item['count'] }} ({{ $item['success'] }} successful, {{ $item['errors'] }} errors, {{ $item['rate'] }} success)
@empty
No aggregate activity recorded.
@endforelse

Top errors:
@forelse($report['errors'] as $item)
{{ $item['label'] }}: {{ $item['count'] }}
@empty
No errors recorded in this period.
@endforelse

Detailed Error Log ({{ $report['error_detail_count'] }} diagnostic events; includes recovered primary failures and jobs):
@if($report['error_details_missing'] > 0)
At least {{ $report['error_details_missing'] }} aggregate errors have no matching diagnostic record. Historical URLs were not retained.
@endif
@if($report['error_details_incomplete'])
Some diagnostic records may be missing (storage limit, unreadable or incomplete journal).
@endif
@if($report['error_csv'] !== null)
Showing the first 10 events. The attached save-it-error-details.csv contains all retained events for this period.
@endif
@forelse($report['error_details'] as $event)
{{ $event['time'] }} | {{ $event['code'] }}
Submitted URL: {{ $event['url'] ?? 'Unavailable' }}
Provider: {{ $event['provider'] }} | Operation: {{ $event['operation'] }}
Extractor: {{ $event['source'] }} | Fallback: {{ $event['fallback'] }}
Error: {{ $event['message'] }}
HTTP status: {{ $event['http_status'] ?? 'Unknown' }} | Upstream status: {{ $event['upstream_status'] ?? 'Unknown' }}
Request ID: {{ $event['request_id'] }} | Version: {{ $event['version'] }}

@empty
No detailed error records available for this period.
@endforelse

Top countries:
@forelse($report['countries'] as $item)
{{ $item['label'] }}: {{ $item['count'] }}
@empty
No aggregate country data recorded.
@endforelse

Current operations snapshot:
Queue depth: {{ $report['queue_depth'] }} | Failed jobs: {{ $report['failed_jobs'] }}
@foreach($report['storage'] as $item)
{{ $item['label'] }}: {{ $item['size'] }}, {{ $item['count'] }} files
@endforeach
Total runtime storage: {{ $report['total_storage'] }}, {{ $report['total_files'] }} files

Aggregate usage metrics and private error diagnostics. Submitted URLs are retained on the server for up to 30 days (access secrets masked); raw visitor IPs and download tokens are not included. Reports are for the configured administrator only.
