//
// AUTO-GENERATED FILE, DO NOT MODIFY!
//
// @dart=2.18

// ignore_for_file: unused_element, unused_import
// ignore_for_file: always_put_required_named_parameters_first
// ignore_for_file: constant_identifier_names
// ignore_for_file: lines_longer_than_80_chars

part of vouch_api;

class ApiCall {
  /// Returns a new [ApiCall] instance.
  ApiCall({
    required this.title,
    required this.apiName,
    required this.apiDescription,
    required this.ruleName,
    this.ruleMatches = const [],
    required this.method,
    required this.path,
    required this.query,
    required this.reason,
    this.bodyRows = const [],
    required this.bodyRowsTruncated,
    required this.raw,
  });

  /// What the call does, in plain words, written by the broker from the method and path.
  String title;

  /// The API's short name in the owner's setup.
  String apiName;

  String? apiDescription;

  /// The rule of the grant that this call matched.
  String ruleName;

  /// Every method and path the rule covers. `*` is one path segment, `**` any number.
  List<String> ruleMatches;

  ApiCallMethodEnum method;

  /// The path as it will be sent, without the query.
  String path;

  /// The query string as it will be sent, without the `?`. Null when there is none.
  String? query;

  /// The agent's stated reason, shown as written. One line.
  String? reason;

  /// The request body as labelled rows, at most 50. A nested value has a dotted label. A value may be empty and may have line breaks; values under secret-looking names are masked and long values shortened by the broker. Empty when there is no body or it is not something that can be shown as rows.
  List<ApiCallBodyRowsInner> bodyRows;

  /// True when the body has more than the rows shown. Say so on the card.
  bool bodyRowsTruncated;

  ApiCallRaw? raw;

  @override
  bool operator ==(Object other) =>
      identical(this, other) ||
      other is ApiCall &&
          other.title == title &&
          other.apiName == apiName &&
          other.apiDescription == apiDescription &&
          other.ruleName == ruleName &&
          _deepEquality.equals(other.ruleMatches, ruleMatches) &&
          other.method == method &&
          other.path == path &&
          other.query == query &&
          other.reason == reason &&
          _deepEquality.equals(other.bodyRows, bodyRows) &&
          other.bodyRowsTruncated == bodyRowsTruncated &&
          other.raw == raw;

  @override
  int get hashCode =>
      // ignore: unnecessary_parenthesis
      (title.hashCode) +
      (apiName.hashCode) +
      (apiDescription == null ? 0 : apiDescription!.hashCode) +
      (ruleName.hashCode) +
      (ruleMatches.hashCode) +
      (method.hashCode) +
      (path.hashCode) +
      (query == null ? 0 : query!.hashCode) +
      (reason == null ? 0 : reason!.hashCode) +
      (bodyRows.hashCode) +
      (bodyRowsTruncated.hashCode) +
      (raw == null ? 0 : raw!.hashCode);

  @override
  String toString() =>
      'ApiCall[title=$title, apiName=$apiName, apiDescription=$apiDescription, ruleName=$ruleName, ruleMatches=$ruleMatches, method=$method, path=$path, query=$query, reason=$reason, bodyRows=$bodyRows, bodyRowsTruncated=$bodyRowsTruncated, raw=$raw]';

  Map<String, dynamic> toJson() {
    final json = <String, dynamic>{};
    json[r'title'] = this.title;
    json[r'api_name'] = this.apiName;
    if (this.apiDescription != null) {
      json[r'api_description'] = this.apiDescription;
    } else {
      json[r'api_description'] = null;
    }
    json[r'rule_name'] = this.ruleName;
    json[r'rule_matches'] = this.ruleMatches;
    json[r'method'] = this.method;
    json[r'path'] = this.path;
    if (this.query != null) {
      json[r'query'] = this.query;
    } else {
      json[r'query'] = null;
    }
    if (this.reason != null) {
      json[r'reason'] = this.reason;
    } else {
      json[r'reason'] = null;
    }
    json[r'body_rows'] = this.bodyRows;
    json[r'body_rows_truncated'] = this.bodyRowsTruncated;
    if (this.raw != null) {
      json[r'raw'] = this.raw;
    } else {
      json[r'raw'] = null;
    }
    return json;
  }

  /// Returns a new [ApiCall] instance and imports its values from
  /// [value] if it's a [Map], null otherwise.
  // ignore: prefer_constructors_over_static_methods
  static ApiCall? fromJson(dynamic value) {
    if (value is Map) {
      final json = value.cast<String, dynamic>();

      // Ensure that the map contains the required keys.
      // Note 1: the values aren't checked for validity beyond being non-null.
      // Note 2: this code is stripped in release mode!
      assert(() {
        assert(json.containsKey(r'title'),
            'Required key "ApiCall[title]" is missing from JSON.');
        assert(json[r'title'] != null,
            'Required key "ApiCall[title]" has a null value in JSON.');
        assert(json.containsKey(r'api_name'),
            'Required key "ApiCall[api_name]" is missing from JSON.');
        assert(json[r'api_name'] != null,
            'Required key "ApiCall[api_name]" has a null value in JSON.');
        assert(json.containsKey(r'api_description'),
            'Required key "ApiCall[api_description]" is missing from JSON.');
        assert(json.containsKey(r'rule_name'),
            'Required key "ApiCall[rule_name]" is missing from JSON.');
        assert(json[r'rule_name'] != null,
            'Required key "ApiCall[rule_name]" has a null value in JSON.');
        assert(json.containsKey(r'rule_matches'),
            'Required key "ApiCall[rule_matches]" is missing from JSON.');
        assert(json[r'rule_matches'] != null,
            'Required key "ApiCall[rule_matches]" has a null value in JSON.');
        assert(json.containsKey(r'method'),
            'Required key "ApiCall[method]" is missing from JSON.');
        assert(json[r'method'] != null,
            'Required key "ApiCall[method]" has a null value in JSON.');
        assert(json.containsKey(r'path'),
            'Required key "ApiCall[path]" is missing from JSON.');
        assert(json[r'path'] != null,
            'Required key "ApiCall[path]" has a null value in JSON.');
        assert(json.containsKey(r'query'),
            'Required key "ApiCall[query]" is missing from JSON.');
        assert(json.containsKey(r'reason'),
            'Required key "ApiCall[reason]" is missing from JSON.');
        assert(json.containsKey(r'body_rows'),
            'Required key "ApiCall[body_rows]" is missing from JSON.');
        assert(json[r'body_rows'] != null,
            'Required key "ApiCall[body_rows]" has a null value in JSON.');
        assert(json.containsKey(r'body_rows_truncated'),
            'Required key "ApiCall[body_rows_truncated]" is missing from JSON.');
        assert(json[r'body_rows_truncated'] != null,
            'Required key "ApiCall[body_rows_truncated]" has a null value in JSON.');
        assert(json.containsKey(r'raw'),
            'Required key "ApiCall[raw]" is missing from JSON.');
        return true;
      }());

      return ApiCall(
        title: mapValueOfType<String>(json, r'title')!,
        apiName: mapValueOfType<String>(json, r'api_name')!,
        apiDescription: mapValueOfType<String>(json, r'api_description'),
        ruleName: mapValueOfType<String>(json, r'rule_name')!,
        ruleMatches: json[r'rule_matches'] is Iterable
            ? (json[r'rule_matches'] as Iterable)
                .cast<String>()
                .toList(growable: false)
            : const [],
        method: ApiCallMethodEnum.fromJson(json[r'method'])!,
        path: mapValueOfType<String>(json, r'path')!,
        query: mapValueOfType<String>(json, r'query'),
        reason: mapValueOfType<String>(json, r'reason'),
        bodyRows: ApiCallBodyRowsInner.listFromJson(json[r'body_rows']),
        bodyRowsTruncated: mapValueOfType<bool>(json, r'body_rows_truncated')!,
        raw: ApiCallRaw.fromJson(json[r'raw']),
      );
    }
    return null;
  }

  static List<ApiCall> listFromJson(
    dynamic json, {
    bool growable = false,
  }) {
    final result = <ApiCall>[];
    if (json is List && json.isNotEmpty) {
      for (final row in json) {
        final value = ApiCall.fromJson(row);
        if (value != null) {
          result.add(value);
        }
      }
    }
    return result.toList(growable: growable);
  }

  static Map<String, ApiCall> mapFromJson(dynamic json) {
    final map = <String, ApiCall>{};
    if (json is Map && json.isNotEmpty) {
      json = json.cast<String, dynamic>(); // ignore: parameter_assignments
      for (final entry in json.entries) {
        final value = ApiCall.fromJson(entry.value);
        if (value != null) {
          map[entry.key] = value;
        }
      }
    }
    return map;
  }

  // maps a json object with a list of ApiCall-objects as value to a dart map
  static Map<String, List<ApiCall>> mapListFromJson(
    dynamic json, {
    bool growable = false,
  }) {
    final map = <String, List<ApiCall>>{};
    if (json is Map && json.isNotEmpty) {
      // ignore: parameter_assignments
      json = json.cast<String, dynamic>();
      for (final entry in json.entries) {
        map[entry.key] = ApiCall.listFromJson(
          entry.value,
          growable: growable,
        );
      }
    }
    return map;
  }

  /// The list of required keys that must be present in a JSON.
  static const requiredKeys = <String>{
    'title',
    'api_name',
    'api_description',
    'rule_name',
    'rule_matches',
    'method',
    'path',
    'query',
    'reason',
    'body_rows',
    'body_rows_truncated',
    'raw',
  };
}

enum ApiCallMethodEnum {
  GET._(r'GET'),
  HEAD._(r'HEAD'),
  POST._(r'POST'),
  PUT._(r'PUT'),
  PATCH._(r'PATCH'),
  DELETE._(r'DELETE'),
  OPTIONS._(r'OPTIONS'),
  ;

  /// Instantiate a new enum with the provided value.
  const ApiCallMethodEnum._(this._value);

  /// The underlying value of this enum member.
  final String _value;

  @override
  String toString() => _value;

  /// Encodes this enum as a value suitable for JSON.
  String toJson() => _value;

  /// Returns the instance of [ApiCallMethodEnum] that was successfully decoded
  /// from the passed [value] on success, null otherwise.
  static ApiCallMethodEnum? fromJson(dynamic value) =>
      ApiCallMethodEnumTypeTransformer().decode(value);

  /// Returns a [List] containing instances of [ApiCallMethodEnum]
  /// that were successfully decoded from the passed [JSON][json].
  static List<ApiCallMethodEnum> listFromJson(
    dynamic json, {
    bool growable = false,
  }) {
    final result = <ApiCallMethodEnum>[];
    if (json is List && json.isNotEmpty) {
      for (final row in json) {
        final value = ApiCallMethodEnum.fromJson(row);
        if (value != null) {
          result.add(value);
        }
      }
    }
    return result.toList(growable: growable);
  }
}

/// Transformation class that can [encode] an instance of [ApiCallMethodEnum] to String,
/// and [decode] dynamic data back to [ApiCallMethodEnum].
class ApiCallMethodEnumTypeTransformer {
  factory ApiCallMethodEnumTypeTransformer() =>
      _instance ??= const ApiCallMethodEnumTypeTransformer._();

  const ApiCallMethodEnumTypeTransformer._();

  String encode(ApiCallMethodEnum data) => data._value;

  /// Returns the instance of [ApiCallMethodEnum] that was successfully decoded
  /// from the passed [data] value on success, null otherwise.
  ///
  /// If [allowNull] is true and the [dynamic value][data] cannot be decoded successfully,
  /// then null is returned. However, if [allowNull] is false and the [dynamic value][data]
  /// cannot be decoded successfully, then an [UnimplementedError] is thrown.
  ///
  /// The [allowNull] is very handy when an API changes and a new enum value is added or removed,
  /// and users are still using an old app with the old code.
  ApiCallMethodEnum? decode(dynamic data, {bool allowNull = true}) {
    if (data is ApiCallMethodEnum) {
      return data;
    }
    if (data != null) {
      switch (data) {
        case r'GET':
          return ApiCallMethodEnum.GET;
        case r'HEAD':
          return ApiCallMethodEnum.HEAD;
        case r'POST':
          return ApiCallMethodEnum.POST;
        case r'PUT':
          return ApiCallMethodEnum.PUT;
        case r'PATCH':
          return ApiCallMethodEnum.PATCH;
        case r'DELETE':
          return ApiCallMethodEnum.DELETE;
        case r'OPTIONS':
          return ApiCallMethodEnum.OPTIONS;
        default:
          if (!allowNull) {
            throw ArgumentError('Unknown enum value to decode: $data');
          }
      }
    }
    return null;
  }

  /// The singleton instance of this transformer.
  static ApiCallMethodEnumTypeTransformer? _instance;
}
