<?php

namespace App\Services\Analytics;

use App\Models\UsageMetricBucket;
use Illuminate\Http\Request;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Log;
use Illuminate\Support\Facades\Schema;

final class UsageMetrics
{
    public function record(Request $request, string $operation, bool $successful, string $provider = 'unknown', ?string $errorCode = null, array $diagnostic = []): void
    {
        try {
            if (! $successful) {
                $diagnostic['url'] ??= $request->input('url');
                $provider = OperationalErrors::provider($diagnostic['url'], $provider);
                app(OperationalErrors::class)->record($operation, $provider, $errorCode ?? 'unknown', $diagnostic);
            }
        } catch (\Throwable) {
            // Still attempt aggregate metrics when diagnostics are unavailable.
        }

        try {
            if (! Schema::hasTable('usage_metric_buckets')) {
                return;
            }
            $values = [
                'bucket_start' => now()->startOfHour()->toDateTimeString(),
                'provider' => $this->safe($provider, 32),
                'operation' => $this->safe($operation, 32),
                'successful' => $successful,
                'error_code' => $this->safe($errorCode ?? '', 80),
                'country_code' => app(CountryResolver::class)->resolve($request),
            ];
            UsageMetricBucket::query()->firstOrCreate($values, ['count' => 0])->increment('count');
        } catch (\Throwable) {
            // Metrics must never make anonymous application traffic unavailable.
        }
    }

    /** @return array<string, mixed> */
    public function summary(int $hours = 24): array
    {
        $since = now()->subHours($hours)->startOfHour();
        $rows = UsageMetricBucket::query()->where('bucket_start', '>=', $since)->get();
        $total = $rows->sum('count');
        $success = $rows->where('successful', true)->sum('count');

        return ['rows' => $rows, 'total' => $total, 'success' => $success, 'failed' => $total - $success];
    }

    public function reset(): void
    {
        if (! Schema::hasTable('usage_metric_buckets')) {
            return;
        }

        DB::transaction(static function (): void {
            UsageMetricBucket::query()->delete();
        });

        Log::info('Admin analytics history reset.');
    }

    private function safe(string $value, int $limit): string
    {
        $value = strtolower(preg_replace('/[^a-z0-9_-]/', '', $value) ?? '');

        return substr($value, 0, $limit) ?: 'unknown';
    }
}
