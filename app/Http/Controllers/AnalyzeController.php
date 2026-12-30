<?php

namespace App\Http\Controllers;

use App\Http\Requests\AnalyzeUrlRequest;
use App\Services\Analytics\OperationalErrors;
use App\Services\Analytics\UsageMetrics;
use App\Services\Extractor\ExtractorException;
use App\Services\Extractor\ExtractorInputException;
use App\Services\MediaUrlAnalyzer;
use Illuminate\Http\JsonResponse;
use Illuminate\Validation\ValidationException;
use InvalidArgumentException;

class AnalyzeController extends Controller
{
    public function __invoke(AnalyzeUrlRequest $request, MediaUrlAnalyzer $analyzer, UsageMetrics $metrics): JsonResponse
    {
        $url = $request->string('url')->toString();
        $provider = OperationalErrors::provider($url);
        try {
            $data = $analyzer->analyze($url);
        } catch (InvalidArgumentException $exception) {
            $diagnostic = $exception instanceof ExtractorInputException ? $exception->diagnostic : [];
            $metrics->record($request, 'analyze', false, OperationalErrors::provider($url, $diagnostic['provider'] ?? $provider), $diagnostic['code'] ?? 'invalid_url', [
                'message' => $exception->getMessage(), 'http_status' => 422, ...$diagnostic, 'url' => $url,
            ]);
            throw ValidationException::withMessages([
                'url' => [$exception->getMessage()],
            ]);
        } catch (ExtractorException $exception) {
            $diagnostic = $exception->diagnostic;
            $metrics->record($request, 'analyze', false, OperationalErrors::provider($url, $diagnostic['provider'] ?? $provider), $diagnostic['code'] ?? $exception->publicCode, [
                'message' => $exception->getMessage(), 'http_status' => $exception->httpStatus,
                'request_id' => $exception->requestId, ...$diagnostic, 'url' => $url,
            ]);

            return response()->json([
                'error' => [
                    'code' => $exception->publicCode,
                    'message' => $exception->getMessage(),
                    'request_id' => $exception->requestId,
                ],
            ], $exception->httpStatus);
        } catch (\Throwable $exception) {
            $metrics->record($request, 'analyze', false, $provider, 'internal_error', [
                'message' => 'Unexpected analysis failure: '.$exception::class, 'http_status' => 500, 'url' => $url,
            ]);

            throw $exception;
        }

        $metrics->record($request, 'analyze', true, is_string($data['platform'] ?? null) ? $data['platform'] : 'unknown');

        return response()->json(['data' => $data]);
    }
}
