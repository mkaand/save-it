<?php

namespace App\Http\Requests;

use App\Services\Analytics\UsageMetrics;
use Illuminate\Contracts\Validation\Validator;
use Illuminate\Foundation\Http\FormRequest;

class AnalyzeUrlRequest extends FormRequest
{
    public function authorize(): bool
    {
        return true;
    }

    /**
     * @return array<string, array<int, string>>
     */
    public function rules(): array
    {
        return [
            'url' => ['bail', 'required', 'string', 'max:2048'],
            'cf-turnstile-response' => ['nullable', 'string', 'max:2048'],
        ];
    }

    protected function failedValidation(Validator $validator)
    {
        app(UsageMetrics::class)->record($this, 'analyze', false, 'unknown', 'validation_error', [
            'message' => 'Submitted analysis request failed validation.', 'http_status' => 422,
        ]);

        parent::failedValidation($validator);
    }

    /**
     * @return array<string, string>
     */
    public function messages(): array
    {
        return [
            'url.required' => 'Paste a media URL to analyze.',
            'url.string' => 'The media URL must be text.',
            'url.max' => 'The media URL is too long.',
        ];
    }
}
