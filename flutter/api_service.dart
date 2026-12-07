import 'dart:convert';
import 'dart:io';

import 'package:http/http.dart' as http;

/// SiteShield API client.
///
/// Talks to the FastAPI backend in `main.py`. All ingest calls use
/// multipart/form-data — the backend does NOT accept a JSON body on
/// /ingest (that mismatch caused the historical HTTP 500s).
///
/// Configure the backend URL at build time:
///   flutter run --dart-define=SITESHIELD_BASE_URL=https://your-app.onrender.com
/// and, once the backend has an API key set:
///   flutter run --dart-define=SITESHIELD_API_KEY=your-key
class ApiService {
  static const String baseUrl = String.fromEnvironment(
    'SITESHIELD_BASE_URL',
    // Default points at the live Render backend (go-live 2026-12-07);
    // override per environment with --dart-define if needed.
    defaultValue: 'https://siteshield-backend.onrender.com',
  );

  static const String _apiKey = String.fromEnvironment('SITESHIELD_API_KEY');

  static Map<String, String> get _authHeaders =>
      _apiKey.isEmpty ? const {} : {'X-API-Key': _apiKey};

  /// Sends a typed site note (with optional photo/file) to POST /ingest.
  ///
  /// Returns the stored record as JSON, including:
  ///   category         e.g. "defect"
  ///   confidence       0.0–1.0
  ///   matched_keywords keywords that drove the classification
  ///   status           "new"
  static Future<Map<String, dynamic>> sendSiteIngest({
    required String userId,
    required String projectId,
    required String rawText,
    String? title,
    String? source,
    File? mediaFile,
  }) async {
    final uri = Uri.parse('$baseUrl/ingest');
    final request = http.MultipartRequest('POST', uri);
    request.headers.addAll(_authHeaders);
    request.fields['user_id'] = userId;
    request.fields['project_id'] = projectId;
    request.fields['raw_text'] = rawText;
    if (title != null && title.isNotEmpty) request.fields['title'] = title;
    if (source != null && source.isNotEmpty) request.fields['source'] = source;
    if (mediaFile != null) {
      request.files.add(await http.MultipartFile.fromPath('file', mediaFile.path));
    }
    return _send(request, action: 'process site record');
  }

  /// Sends a recorded voice note to POST /ingest/voice.
  ///
  /// The backend transcribes + translates (Whisper/Deepgram when configured,
  /// clearly-marked stub otherwise), classifies the English text, and
  /// returns the record including transcript/translation and a `voice`
  /// block describing the provider used.
  static Future<Map<String, dynamic>> sendVoiceIngest({
    required String userId,
    required String projectId,
    required File audioFile,
    String? language, // e.g. 'ro', 'pl', 'en'; omit for auto-detect
    String? title,
  }) async {
    final uri = Uri.parse('$baseUrl/ingest/voice');
    final request = http.MultipartRequest('POST', uri);
    request.headers.addAll(_authHeaders);
    request.fields['user_id'] = userId;
    request.fields['project_id'] = projectId;
    if (language != null) request.fields['language'] = language;
    if (title != null && title.isNotEmpty) request.fields['title'] = title;
    request.files.add(await http.MultipartFile.fromPath('file', audioFile.path));
    return _send(request, action: 'process voice note');
  }

  /// Fetches recent records for a project (newest first).
  static Future<List<Map<String, dynamic>>> fetchRecords({
    required String projectId,
    String? category,
    int limit = 50,
  }) async {
    final uri = Uri.parse('$baseUrl/ingest').replace(queryParameters: {
      'project_id': projectId,
      if (category != null) 'category': category,
      'limit': '$limit',
    });
    final response = await http.get(uri, headers: _authHeaders);
    final decoded = _decode(response, action: 'fetch records');
    final items = (decoded['items'] as List<dynamic>? ?? const []);
    return items.cast<Map<String, dynamic>>();
  }

  /// Fetches the daily diary rollup for a project (date defaults to today).
  static Future<Map<String, dynamic>> fetchDiary({
    required String projectId,
    String? date, // YYYY-MM-DD
  }) async {
    final uri = Uri.parse('$baseUrl/projects/$projectId/diary').replace(
      queryParameters: {if (date != null) 'date': date},
    );
    final response = await http.get(uri, headers: _authHeaders);
    return _decode(response, action: 'fetch diary');
  }

  /// Updates a record's status: new | reviewed | actioned | closed.
  static Future<Map<String, dynamic>> updateStatus({
    required String recordId,
    required String status,
  }) async {
    final uri = Uri.parse('$baseUrl/ingest/$recordId');
    final response = await http.patch(
      uri,
      headers: {..._authHeaders, 'Content-Type': 'application/json'},
      body: jsonEncode({'status': status}),
    );
    return _decode(response, action: 'update record status');
  }

  // ------------------------------------------------------------------------
  // Internals: surface the backend's error body instead of a bare status.
  // ------------------------------------------------------------------------

  static Future<Map<String, dynamic>> _send(
    http.MultipartRequest request, {
    required String action,
  }) async {
    final streamed = await request.send();
    final response = await http.Response.fromStream(streamed);
    return _decode(response, action: action);
  }

  static Map<String, dynamic> _decode(http.Response response, {required String action}) {
    Map<String, dynamic>? body;
    try {
      final parsed = jsonDecode(response.body);
      if (parsed is Map<String, dynamic>) body = parsed;
    } catch (_) {
      body = null;
    }
    if (response.statusCode >= 200 && response.statusCode < 300 && body != null) {
      return body;
    }
    // Include the server's detail message (and raw body as fallback) so a
    // 422/500 is debuggable from the app instead of a generic failure.
    final detail = body?['detail']?.toString() ?? response.body;
    throw SiteShieldApiException(
      'Failed to $action (HTTP ${response.statusCode}): $detail',
      statusCode: response.statusCode,
      responseBody: response.body,
    );
  }
}

class SiteShieldApiException implements Exception {
  SiteShieldApiException(this.message, {required this.statusCode, required this.responseBody});

  final String message;
  final int statusCode;
  final String responseBody;

  @override
  String toString() => message;
}
