<?php

namespace Tests\Feature;

use App\Mail\OperationalReport;
use App\Services\Analytics\OperationalErrors;
use App\Services\Analytics\UsageMetrics;
use App\Services\Reports\OperationalReportData;
use App\Services\Reports\OperationalReportService;
use Carbon\Carbon;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Facades\File;
use Illuminate\Support\Facades\Http;
use Illuminate\Support\Facades\Mail;
use Tests\TestCase;

final class OperationalErrorDiagnosticsTest extends TestCase
{
    use RefreshDatabase;

    private string $originalStorage;

    private string $isolatedStorage;

    protected function setUp(): void
    {
        parent::setUp();
        $this->originalStorage = storage_path();
        $this->isolatedStorage = sys_get_temp_dir().'/save-it-diagnostics-'.bin2hex(random_bytes(8));
        app()->useStoragePath($this->isolatedStorage);
        $this->travelTo(Carbon::parse('2026-12-30 06:00:00', 'UTC'));
    }

    protected function tearDown(): void
    {
        app()->useStoragePath($this->originalStorage);
        File::deleteDirectory($this->isolatedStorage);
        parent::tearDown();
    }

    public function test_failed_analysis_records_submitted_url_actual_provider_and_diagnostic(): void
    {
        $url = 'https://www.facebook.com/reel/123456789012?ref=share&access_token=do-not-retain';
        Http::fake(fn ($request) => Http::response([
            'error' => [
                'code' => 'provider_response_changed',
                'message' => 'Expected media data was missing.',
                'request_id' => $request->data()['request_id'],
                'details' => ['provider' => 'facebook', 'upstream_status' => 403],
            ],
        ], 502));
        $this->postJson('/api/analyze', ['url' => $url])->assertStatus(502);
        $this->assertDatabaseHas('usage_metric_buckets', [
            'provider' => 'facebook', 'successful' => false, 'error_code' => 'provider_response_changed',
        ]);
        $journal = app(OperationalErrors::class)->collect(now()->subHours(24), now(), 'Europe/Istanbul');
        $this->assertCount(1, $journal['rows']);
        $event = $journal['rows'][0];
        $this->assertSame('https://www.facebook.com/reel/123456789012?ref=share&access_token=[REDACTED]', $event['url']);
        $this->assertSame('Expected media data was missing.', $event['message']);
        $this->assertSame(502, $event['http_status']);
        $this->assertSame(403, $event['upstream_status']);
        $this->assertNotSame('unknown', $event['request_id']);
        $this->assertStringContainsString('09:00:00', $event['time']);
        $this->assertStringNotContainsString('do-not-retain', File::get(storage_path('app/private/operational-errors/2026-12-30.jsonl')));

        config(['mail.default' => 'smtp', 'mail.mailers.smtp.host' => 'localhost']);
        Mail::fake();
        $this->assertTrue(app(OperationalReportService::class)->sendNow('admin@example.test', 24));
        Mail::assertSent(OperationalReport::class, function (OperationalReport $mail): bool {
            $mail->assertSeeInHtml('Detailed Error Log');
            $mail->assertSeeInHtml('Expected media data was missing.');
            $mail->assertSeeInText('provider_response_changed');
            $mail->assertDontSeeInHtml('do-not-retain');

            return $mail->report['error_detail_count'] === 1 && $mail->report['error_details_missing'] === 0;
        });
    }

    public function test_csv_and_retention_and_secret_redaction(): void
    {
        $journal = app(OperationalErrors::class);
        $this->travel(-31)->days();
        $journal->record('analyze', 'x', 'expired_record', ['url' => 'https://x.com/a/status/123']);
        $this->travel(31)->days();
        for ($i = 0; $i < 11; $i++) {
            $journal->record('analyze', 'x', 'upstream_unavailable', [
                'url' => 'https://user:password-secret@x.com/a/status/123?token=secret-value#fragment-secret',
                'message' => '=diagnostic <script>test</script>',
                'source' => 'direct', 'fallback' => 'successful',
            ]);
        }
        $journal->cleanup();
        $this->assertCount(1, glob(storage_path('app/private/operational-errors/*.jsonl')));
        $details = $journal->collect(now()->subDays(7), now(), 'UTC');
        $data = app(OperationalReportData::class)->build(app(UsageMetrics::class)->summary(), [
            'queue' => ['queue_depth' => 0, 'failed_jobs' => 0], 'storage' => [],
        ], 24, 'UTC', $details);
        $this->assertCount(10, $data['error_details']);
        $this->assertSame(11, $data['error_detail_count']);
        $this->assertTrue($data['warning']);
        $this->assertStringContainsString("'=diagnostic", $data['error_csv']);
        foreach (['password-secret', 'secret-value', 'fragment-secret'] as $secret) {
            $this->assertStringNotContainsString($secret, $data['error_csv']);
        }
        $mail = new OperationalReport($data);
        $this->assertStringNotContainsString('<script>', $mail->render());
        $mail->assertHasAttachedData($data['error_csv'], 'save-it-error-details.csv', ['mime' => 'text/csv']);
    }
}
