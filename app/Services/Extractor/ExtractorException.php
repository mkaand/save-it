<?php

namespace App\Services\Extractor;

use RuntimeException;

final class ExtractorException extends RuntimeException
{
    public function __construct(
        public readonly string $publicCode,
        public readonly int $httpStatus,
        public readonly string $requestId,
        string $message,
        public readonly array $diagnostic = [],
    ) {
        parent::__construct($message);
    }
}
