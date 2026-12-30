<?php

namespace App\Http\Controllers\Downloads;

use App\Http\Controllers\Controller;
use App\Services\Analytics\OperationalErrors;
use App\Services\Analytics\UsageMetrics;
use App\Services\Downloads\DownloadAssetStore;
use App\Services\Downloads\DownloadException;
use App\Services\Downloads\MediaStreamService;
use App\Services\Downloads\YouTubeSourceResolver;
use Illuminate\Http\JsonResponse;
use Illuminate\Http\Request;
use Symfony\Component\HttpFoundation\BinaryFileResponse;
use Symfony\Component\HttpFoundation\StreamedResponse;

final class DownloadController extends Controller
{
    public function __invoke(
        string $token,
        Request $request,
        DownloadAssetStore $store,
        MediaStreamService $streamer,
        YouTubeSourceResolver $youtube,
        UsageMetrics $metrics,
    ): StreamedResponse|BinaryFileResponse|JsonResponse {
        $asset = [];
        $provider = 'unknown';
        try {
            $asset = $store->resolve($token);
            $provider = is_string($asset['provider'] ?? null) ? $asset['provider'] : 'unknown';
            if (($asset['mode'] ?? null) === 'local_file') {
                $path = $asset['path'] ?? null;
                $root = realpath(storage_path('app/private/downloads'));
                $realPath = is_string($path) ? realpath($path) : false;
                if (
                    $root === false
                    || $realPath === false
                    || ! str_starts_with($realPath, $root.DIRECTORY_SEPARATOR)
                    || ! is_file($realPath)
                ) {
                    throw new DownloadException(
                        'download_job_expired',
                        410,
                        'This prepared download is no longer available.',
                    );
                }

                $metrics->record($request, 'download', true, $provider);

                return response()
                    ->download(
                        $realPath,
                        is_string($asset['filename'] ?? null) ? $asset['filename'] : 'media',
                        [
                            'Content-Type' => is_string($asset['mime_type'] ?? null)
                                ? $asset['mime_type']
                                : 'application/octet-stream',
                            'Cache-Control' => 'private, no-store',
                            'X-Content-Type-Options' => 'nosniff',
                            'X-Accel-Buffering' => 'no',
                        ],
                    )
                    // Facebook composites must survive Safari's multiple Range
                    // reads and a subsequent Share preparation. Existing bounded
                    // runtime cleanup expires the private job directory.
                    ->deleteFileAfterSend(! in_array($provider, ['facebook', 'youtube'], true));
            } elseif (($asset['mode'] ?? null) === 'youtube_direct') {
                $asset = $youtube->resolve($asset);
            } elseif (($asset['mode'] ?? null) !== 'proxy') {
                throw new DownloadException(
                    'download_requires_job',
                    409,
                    'This output must be prepared before it can be downloaded.',
                );
            }

            $response = $streamer->stream($asset, $request->header('Range'));
            $metrics->record($request, 'download', true, $provider);

            return $response;
        } catch (DownloadException $exception) {
            $metrics->record($request, 'download', false, $provider, $exception->publicCode, [
                ...OperationalErrors::assetContext($asset),
                'message' => $exception->getMessage(), 'http_status' => $exception->httpStatus,
                'upstream_status' => $exception->upstreamStatus,
            ]);

            return response()->json([
                'error' => [
                    'code' => $exception->publicCode,
                    'message' => $exception->getMessage(),
                ],
            ], $exception->httpStatus, $exception->headers);
        } catch (\Throwable $exception) {
            $metrics->record($request, 'download', false, $provider, 'internal_error', [
                ...OperationalErrors::assetContext($asset),
                'message' => 'Unexpected download failure: '.$exception::class, 'http_status' => 500,
            ]);

            throw $exception;
        }
    }
}
