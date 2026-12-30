<?php

namespace App\Services\Analytics;

use Carbon\CarbonImmutable;
use Carbon\CarbonInterface;
use Illuminate\Support\Facades\Log;

final class OperationalErrors
{
    // Limit anonymous-input disk growth, and keep even a weekly CSV email bounded.
    private const MAX_DAY_BYTES = 1048576;

    private const FIELDS = ['time', 'url', 'provider', 'operation', 'source', 'code', 'message', 'http_status', 'upstream_status', 'request_id', 'fallback', 'version'];

    public function record(string $operation, string $provider, string $code, array $context = []): void
    {
        try {
            $now = now()->utc();
            $row = [
                'time' => $now->toIso8601String(),
                'url' => self::safeUrl($context['url'] ?? null),
                'provider' => self::provider($context['url'] ?? null, $provider),
                'operation' => $this->identifier($operation),
                'source' => in_array($context['source'] ?? null, ['direct', 'alternate'], true) ? $context['source'] : 'unknown',
                'code' => $this->identifier($code),
                'message' => $this->safeMessage($context['message'] ?? null),
                'http_status' => $this->status($context['http_status'] ?? null),
                'upstream_status' => $this->status($context['upstream_status'] ?? null),
                'request_id' => $this->identifier($context['request_id'] ?? null),
                'fallback' => in_array($context['fallback'] ?? null, ['successful', 'failed'], true) ? $context['fallback'] : 'not recorded',
                'version' => $this->identifier(config('app.version')),
            ];
            $line = json_encode($row, JSON_THROW_ON_ERROR | JSON_INVALID_UTF8_SUBSTITUTE | JSON_UNESCAPED_SLASHES)."\n";
            $directory = $this->directory();
            if (! is_dir($directory) && ! @mkdir($directory, 0700, true) && ! is_dir($directory)) {
                throw new \RuntimeException('Cannot create diagnostic directory.');
            }
            $path = $directory.'/'.$now->format('Y-m-d').'.jsonl';
            if (is_link($path)) {
                throw new \RuntimeException('Unexpected diagnostic link.');
            }
            $file = @fopen($path, 'c+b');
            if ($file === false) {
                throw new \RuntimeException('Cannot open diagnostic journal.');
            }
            try {
                @chmod($path, 0600);
                if (! flock($file, LOCK_EX)) {
                    throw new \RuntimeException('Cannot lock diagnostic journal.');
                }
                fseek($file, 0, SEEK_END);
                $size = ftell($file);
                if ($size === false) {
                    throw new \RuntimeException('Cannot inspect diagnostic journal.');
                }
                if ($size < self::MAX_DAY_BYTES) {
                    if ($size + strlen($line) > self::MAX_DAY_BYTES - 128) {
                        // A single explicit marker, padded to the cap; subsequent
                        // writes skip the full file. Never silently imply completeness.
                        $line = str_pad('{"truncated":true}', self::MAX_DAY_BYTES - $size - 1)."\n";
                    }
                    if (fwrite($file, $line) !== strlen($line)) {
                        throw new \RuntimeException('Incomplete diagnostic write.');
                    }
                    fflush($file);
                }
            } finally {
                fclose($file);
            }
        } catch (\Throwable) {
            // Error reporting must never break application traffic or log inputs.
            try {
                Log::warning('operational_error_journal_write_failed');
            } catch (\Throwable) {
                // Even the log destination may be unavailable.
            }
        }
    }

    public function collect(CarbonInterface $since, CarbonInterface $until, string $timezone): array
    {
        $rows = [];
        $incomplete = false;
        $day = $since->toImmutable()->utc()->startOfDay();
        $end = $until->toImmutable()->utc();
        while ($day->lte($end)) {
            $path = $this->directory().'/'.$day->format('Y-m-d').'.jsonl';
            $day = $day->addDay();
            if (! file_exists($path)) {
                continue;
            }
            if (is_link($path) || ($file = @fopen($path, 'rb')) === false) {
                $incomplete = true;

                continue;
            }
            try {
                if (! flock($file, LOCK_SH)) {
                    $incomplete = true;

                    continue;
                }
                while (($line = fgets($file, self::MAX_DAY_BYTES + 1)) !== false) {
                    $row = json_decode($line, true);
                    if (! is_array($row) || isset($row['truncated']) || ! is_string($row['time'] ?? null)) {
                        $incomplete = true;

                        continue;
                    }
                    try {
                        $time = CarbonImmutable::parse($row['time']);
                    } catch (\Throwable) {
                        $incomplete = true;

                        continue;
                    }
                    if ($time->lt($since) || $time->gt($until)) {
                        continue;
                    }
                    // Only fields written by this journal may reach admin email.
                    $row = array_intersect_key($row, array_flip(self::FIELDS));
                    $row['time'] = $time->setTimezone($timezone)->format('Y-m-d H:i:s T');
                    $rows[] = array_replace(array_fill_keys(self::FIELDS, null), $row);
                }
            } finally {
                fclose($file);
            }
        }

        return ['rows' => $rows, 'incomplete' => $incomplete];
    }

    public function cleanup(): void
    {
        $cutoff = now()->utc()->subDays(30)->format('Y-m-d');
        foreach (glob($this->directory().'/*.jsonl') ?: [] as $path) {
            if (! is_link($path) && is_file($path)
                && preg_match('/^\d{4}-\d{2}-\d{2}\.jsonl$/', basename($path))
                && basename($path, '.jsonl') < $cutoff) {
                @unlink($path);
            }
        }
    }

    public static function csv(array $rows): string
    {
        $file = fopen('php://temp', 'w+b');
        fputcsv($file, self::FIELDS, ',', '"', '');
        foreach ($rows as $row) {
            $cells = array_map(static function (string $key) use ($row): string {
                $cell = (string) ($row[$key] ?? '');

                return preg_match('/^[\s]*[=+@-]/', $cell) ? "'".$cell : $cell;
            }, self::FIELDS);
            fputcsv($file, $cells, ',', '"', '');
        }
        rewind($file);
        $csv = stream_get_contents($file);
        fclose($file);

        return $csv;
    }

    public static function assetContext(array $asset): array
    {
        return [
            'url' => $asset['diagnostic_url'] ?? $asset['normalized_url'] ?? $asset['source_page_url'] ?? null,
            'request_id' => $asset['diagnostic_request_id'] ?? null,
            'source' => $asset['diagnostic_source'] ?? null,
        ];
    }

    public static function provider(mixed $url, string $provider = 'unknown'): string
    {
        $known = ['x', 'instagram', 'youtube', 'youtube_shorts', 'facebook', 'tiktok', 'linkedin', 'pinterest'];
        if (in_array($provider, $known, true)) {
            return $provider;
        }
        $host = is_string($url) ? strtolower((string) parse_url($url, PHP_URL_HOST)) : '';
        foreach ([
            'x' => ['x.com', 'twitter.com'], 'instagram' => ['instagram.com'],
            'youtube' => ['youtube.com', 'youtu.be'], 'facebook' => ['facebook.com', 'fb.watch'],
            'tiktok' => ['tiktok.com'], 'linkedin' => ['linkedin.com', 'lnkd.in'],
            'pinterest' => ['pinterest.com', 'pin.it'],
        ] as $name => $domains) {
            foreach ($domains as $domain) {
                if ($host === $domain || str_ends_with($host, '.'.$domain)) {
                    return $name;
                }
            }
        }

        return 'unknown';
    }

    public static function safeUrl(mixed $value): ?string
    {
        if (! is_string($value) || strlen($value) > 2048) {
            return null;
        }
        $parts = parse_url(trim($value));
        if (! is_array($parts) || ! in_array(strtolower($parts['scheme'] ?? ''), ['http', 'https'], true)
            || empty($parts['host'])) {
            return null;
        }
        // Preserve the submitted post and query parameters, not userinfo,
        // fragments (which may contain OAuth credentials), or access secrets.
        $path = preg_replace('~/api/(?:downloads|share-preparations|share-preparation-jobs)/[^/]+~i', '/api/[REDACTED]', $parts['path'] ?? '');
        $url = strtolower($parts['scheme']).'://'.$parts['host'].(isset($parts['port']) ? ':'.$parts['port'] : '').$path;
        if (isset($parts['query'])) {
            $pairs = [];
            foreach (explode('&', $parts['query']) as $pair) {
                [$key, $value] = array_pad(explode('=', $pair, 2), 2, null);
                $decoded = strtolower(urldecode($key));
                $sensitive = preg_match('/auth|cookie|secret|password|passwd|token|turnstile|api.?key|signature|(^|[^a-z])(sig|key|code|session|credential|jwt|expires)([^a-z]|$)/i', $decoded);
                $nested = $value !== null && preg_match('/https?:\/\/|bearer\s|(?:token|password|signature|secret|api.?key)=/i', urldecode($value));
                $pairs[] = $key.($value === null ? '' : '='.(($sensitive || $nested) ? '[REDACTED]' : $value));
            }
            $url .= '?'.implode('&', $pairs);
        }

        return preg_replace('/[\x00-\x1f\x7f]/', '', $url);
    }

    private function directory(): string
    {
        return storage_path('app/private/operational-errors');
    }

    private function identifier(mixed $value): string
    {
        return is_string($value) && preg_match('/^[a-zA-Z0-9_.:-]{1,80}$/', $value) ? $value : 'unknown';
    }

    private function status(mixed $value): ?int
    {
        return is_int($value) && $value >= 100 && $value <= 599 ? $value : null;
    }

    private function safeMessage(mixed $message): string
    {
        if (! is_string($message) || $message === '') {
            return 'No additional diagnostic message was supplied.';
        }
        $message = preg_replace('/\bBearer\s+[^\s]+/i', '[REDACTED]', $message) ?? '';
        $message = preg_replace('/https?:\/\/[^\s]+/i', '[URL redacted]', $message) ?? '';
        $message = preg_replace('/\b(?:authorization|cookie|bearer|password|secret|token|api.?key)\s*(?:[:=]\s*|\s+)[^\s]+/i', '[REDACTED]', $message) ?? '';

        return mb_substr(preg_replace('/[\x00-\x1f\x7f]/', ' ', $message) ?? '', 0, 500);
    }
}
