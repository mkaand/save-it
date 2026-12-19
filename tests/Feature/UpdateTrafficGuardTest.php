<?php

namespace Tests\Feature;

use App\Http\Middleware\UpdateTrafficGuard;
use Illuminate\Http\Request;
use PHPUnit\Framework\Attributes\RunInSeparateProcess;
use Symfony\Component\HttpFoundation\BinaryFileResponse;
use Tests\TestCase;

final class UpdateTrafficGuardTest extends TestCase
{
    private string $directory;

    protected function setUp(): void
    {
        parent::setUp();
        $this->directory = sys_get_temp_dir().'/save-it-guard-'.bin2hex(random_bytes(8));
        mkdir($this->directory, 0700);
        file_put_contents($this->directory.'/traffic.lock', '');
        config(['services.update_guard.enabled' => true, 'services.update_guard.directory' => $this->directory]);
    }

    protected function tearDown(): void
    {
        foreach (glob($this->directory.'/*') ?: [] as $path) {
            unlink($path);
        }
        rmdir($this->directory);
        parent::tearDown();
    }

    public function test_stream_keeps_the_lock_until_its_body_has_been_sent(): void
    {
        $guard = new UpdateTrafficGuard;
        $response = $guard->handle(Request::create('/api/downloads/test'), fn () => response()->stream(static function (): void {
            echo 'body';
        }));
        $probe = fopen($this->directory.'/traffic.lock', 'r+');
        $this->assertFalse(flock($probe, LOCK_EX | LOCK_NB));
        ob_start();
        $response->sendContent();
        $this->assertSame('body', ob_get_clean());
        $this->assertTrue(flock($probe, LOCK_EX | LOCK_NB));
        flock($probe, LOCK_UN);
        fclose($probe);
    }

    #[RunInSeparateProcess]
    public function test_binary_download_keeps_the_lock_after_middleware_returns(): void
    {
        $file = $this->directory.'/media';
        file_put_contents($file, 'media');
        $guard = new UpdateTrafficGuard;
        $response = $guard->handle(Request::create('/api/downloads/test'), fn () => new BinaryFileResponse($file));
        $this->assertInstanceOf(BinaryFileResponse::class, $response);
        $probe = fopen($this->directory.'/traffic.lock', 'r+');
        $this->assertFalse(flock($probe, LOCK_EX | LOCK_NB));
        fclose($probe);
    }

    public function test_exclusive_lock_and_durable_marker_reject_new_api_requests(): void
    {
        $guard = new UpdateTrafficGuard;
        $probe = fopen($this->directory.'/traffic.lock', 'r+');
        flock($probe, LOCK_EX);
        $next = fn () => response('unexpected');
        $blocked = $guard->handle(Request::create('/api/download-jobs', 'POST'), $next);
        $this->assertSame(503, $blocked->getStatusCode());
        $this->assertSame('active', $blocked->headers->get('X-Save-It-Update-Guard'));
        $this->assertSame(200, $guard->handle(Request::create('/health'), fn () => response('ok'))->getStatusCode());
        flock($probe, LOCK_UN);
        fclose($probe);

        file_put_contents($this->directory.'/active', 'update');
        $blocked = $guard->handle(Request::create('/api/share-preparations', 'POST'), $next);
        $this->assertSame(503, $blocked->getStatusCode());
        $this->assertSame('active', $blocked->headers->get('X-Save-It-Update-Guard'));
    }

    public function test_missing_lock_fails_closed(): void
    {
        unlink($this->directory.'/traffic.lock');
        $response = (new UpdateTrafficGuard)->handle(Request::create('/api/analyze', 'POST'), fn () => response('unexpected'));
        $this->assertSame(503, $response->getStatusCode());
        $this->assertSame('unavailable', $response->headers->get('X-Save-It-Update-Guard'));
    }
}
