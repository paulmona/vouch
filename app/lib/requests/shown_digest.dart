import 'dart:convert';

import 'package:crypto/crypto.dart';

import '../api/vouch_api_client.dart';

/// What the request screen displayed, in the contract's fixed order
/// (`DecisionRequest.shown_digest`). The digest goes into the signed
/// decision, so an answer only counts for the request the owner saw.
///
/// Each line is `name=<UTF-8 byte length>:<value>` or `name=-` for null; the
/// length keeps a value with a newline in it unambiguous. Sign-ins and SMS
/// contacts use the first format; API calls and grant changes the second,
/// which covers everything their cards show.
String shownCanonical(ApprovalRequest r) => switch (r.kind) {
  ApprovalRequestKindEnum.apiCall ||
  ApprovalRequestKindEnum.grantChange => _v2(r),
  _ => _v1(r),
};

String _v1(ApprovalRequest r) {
  final c = r.smsContact;
  final b = _Lines('vouch-shown-v1')
    ..add('request_id', r.requestId)
    ..add('kind', r.kind.toJson())
    ..add('agent', r.agent)
    ..add('site', r.site)
    ..add('login_title', r.loginTitle)
    ..add('expires_at', _time(r.expiresAt))
    ..add('sms_phone', c?.phone)
    ..add('sms_name', c?.name)
    ..add('sms_reason', c?.reason);
  return b.toString();
}

String _v2(ApprovalRequest r) {
  final b = _Lines('vouch-shown-v2')
    ..add('request_id', r.requestId)
    ..add('kind', r.kind.toJson())
    ..add('agent', r.agent)
    ..add('site', r.site)
    ..add('expires_at', _time(r.expiresAt))
    ..add(
      'allowed_decisions',
      r.allowedDecisions.map((d) => d.toJson()).join(','),
    )
    ..add('timed_seconds', r.timedSeconds?.toString());

  final a = r.apiCall;
  if (r.kind == ApprovalRequestKindEnum.apiCall && a != null) {
    b
      ..add('title', a.title)
      ..add('api_name', a.apiName)
      ..add('api_description', a.apiDescription)
      ..add('rule_name', a.ruleName);
    for (final m in a.ruleMatches) {
      b.add('rule_match', m);
    }
    b
      ..add('method', a.method.toJson())
      ..add('path', a.path)
      ..add('query', a.query)
      ..add('reason', a.reason);
    for (final row in a.bodyRows) {
      b
        ..add('row', row.label)
        ..add('val', row.value);
    }
    b.add('rows_truncated', '${a.bodyRowsTruncated}');
    final raw = a.raw;
    if (raw == null) {
      b.add('raw', null);
    } else {
      b
        ..add('raw', 'present')
        ..add('raw_content_type', raw.contentType)
        ..add('raw_size', '${raw.sizeBytes}')
        ..add('raw_truncated', '${raw.truncated}')
        ..add('raw_binary', '${raw.binary}')
        ..add('raw_text', raw.text);
    }
  }

  final g = r.grantChange;
  if (r.kind == ApprovalRequestKindEnum.grantChange && g != null) {
    b
      ..add('change', g.change.toJson())
      ..add('grant_name', g.grantName);
    for (final (name, s) in [('before', g.before), ('after', g.after)]) {
      if (s == null) {
        b.add(name, null);
        continue;
      }
      b
        ..add(name, 'present')
        ..add('description', s.description)
        ..add('upstream', s.upstream)
        ..add('upstream_host', s.upstreamHost)
        ..add('secret_ref', s.secretRef)
        ..add('auth', s.auth);
      for (final agent in s.agents) {
        b.add('agent', agent);
      }
      for (final header in s.forward) {
        b.add('forward', header);
      }
      for (final rule in s.rules) {
        b
          ..add('rule', rule.name)
          ..add('longest', rule.longest.toJson());
        for (final m in rule.matches) {
          b.add('match', m);
        }
      }
    }
  }
  return b.toString();
}

/// The server sends JavaScript's toISOString form, which is also what Dart
/// prints for a UTC time with millisecond precision.
String _time(DateTime t) => t.toUtc().toIso8601String();

class _Lines {
  _Lines(String first) {
    _b.write('$first\n');
  }

  final _b = StringBuffer();

  void add(String name, String? value) => _b.write(
    value == null ? '$name=-\n' : '$name=${utf8.encode(value).length}:$value\n',
  );

  @override
  String toString() => _b.toString();
}

/// Lower-case hex SHA-256 of [shownCanonical].
String shownDigest(ApprovalRequest r) =>
    sha256.convert(utf8.encode(shownCanonical(r))).toString();
