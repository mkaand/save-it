<?php

namespace App\Http\Middleware;

use App\Services\Analytics\UsageMetrics;
use App\Services\Settings\Turnstile;
use Closure;
use Illuminate\Http\JsonResponse;
use Illuminate\Http\Request;
use Symfony\Component\HttpFoundation\Response;

final class VerifyTurnstile
{
    public function __construct(private readonly Turnstile $turnstile) {}

    public function handle(Request $request, Closure $next): Response
    {
        if (! $this->turnstile->verify($request)) {
            app(UsageMetrics::class)->record($request, 'analyze', false, 'unknown', 'challenge_failed', [
                'message' => 'Security verification failed.', 'http_status' => 422,
            ]);

            return new JsonResponse(['error' => ['code' => 'challenge_failed', 'message' => 'Security verification failed. Please try again.']], 422);
        }

        return $next($request);
    }
}
