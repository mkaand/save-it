<?php

namespace App\Services\Extractor;

use InvalidArgumentException;

final class ExtractorInputException extends InvalidArgumentException
{
    public function __construct(string $message, public readonly array $diagnostic)
    {
        parent::__construct($message);
    }
}
