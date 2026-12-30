<?php

namespace App\Mail;

use Illuminate\Mail\Mailable;
use Illuminate\Mail\Mailables\Attachment;
use Illuminate\Mail\Mailables\Content;
use Illuminate\Mail\Mailables\Envelope;

final class OperationalReport extends Mailable
{
    /** @param array<string, mixed> $report */
    public function __construct(public readonly array $report) {}

    public function envelope(): Envelope
    {
        return new Envelope(subject: 'Save It operational report');
    }

    public function attachments(): array
    {
        return is_string($this->report['error_csv'] ?? null)
            ? [Attachment::fromData(fn () => $this->report['error_csv'], 'save-it-error-details.csv')->withMime('text/csv')]
            : [];
    }

    public function content(): Content
    {
        return new Content(view: 'mail.operational-report', text: 'mail.operational-report-text');
    }
}
