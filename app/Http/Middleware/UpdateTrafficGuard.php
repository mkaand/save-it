<?php

namespace App\Http\Middleware;

use Closure;
use Illuminate\Http\Request;
use Symfony\Component\HttpFoundation\BinaryFileResponse;
use Symfony\Component\HttpFoundation\Response;
use Symfony\Component\HttpFoundation\StreamedResponse;

final class UpdateTrafficGuard
{
    public function handle(Request $request, Closure $next): Response
    {
        if (! config('services.update_guard.enabled') || ! $request->is('api/*')) {
            return $next($request);
        }

        $directory = (string) config('services.update_guard.directory');
        $lock = @fopen($directory.'/traffic.lock', 'r');
        if ($lock === false) {
            return $this->unavailable('unavailable');
        }
        if (! flock($lock, LOCK_SH | LOCK_NB)) {
            fclose($lock);

            return $this->unavailable('active');
        }
        if (file_exists($directory.'/active')) {
            flock($lock, LOCK_UN);
            fclose($lock);

            return $this->unavailable('active');
        }

        $release = static function () use (&$lock): void {
            if (is_resource($lock)) {
                flock($lock, LOCK_UN);
                fclose($lock);
                $lock = null;
            }
        };
        // BinaryFileResponse sends its body after middleware has returned.
        register_shutdown_function($release);

        try {
            $response = $next($request);
            if ($response instanceof StreamedResponse) {
                $callback = $response->getCallback();
                if ($callback === null) {
                    $release();
                } else {
                    $response->setCallback(static function () use ($callback, $release): void {
                        try {
                            $callback();
                        } finally {
                            $release();
                        }
                    });
                }
            } elseif (! $response instanceof BinaryFileResponse) {
                $release();
            }

            return $response;
        } catch (\Throwable $exception) {
            $release();
            throw $exception;
        }
    }

    private function unavailable(string $reason): Response
    {
        return response()->json([
            'error' => ['code' => 'update_in_progress', 'message' => 'Please retry shortly.'],
        ], 503, [
            'Retry-After' => '30',
            'X-Save-It-Update-Guard' => $reason,
            'X-Save-It-Queue-DB' => $this->queueDatabase(),
        ]);
    }

    private function queueDatabase(): string
    {
        $connection = config('queue.connections.redis.connection');
        if (! is_string($connection) || config('queue.default') !== 'redis') {
            return 'unsafe';
        }
        $redis = config('database.redis.'.$connection);
        if (! is_array($redis) || ($redis['host'] ?? null) !== 'redis'
            || ! empty($redis['url']) || (string) ($redis['port'] ?? '') !== '6379') {
            return 'unsafe';
        }
        $database = (string) ($redis['database'] ?? '');

        return in_array($database, ['0', '1'], true) ? $database : 'unsafe';
    }
}
