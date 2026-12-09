import 'package:vouch_api/api.dart';

import '../model/decision.dart';

/// Fake requests and a fake decider, for the debug preview and tests. Nothing
/// here talks to a server.
abstract final class SampleRequests {
  static ApprovalRequest signIn({
    DateTime? now,
    Duration remaining = const Duration(minutes: 4, seconds: 32),
    String? loginTitle = 'Example',
    ApprovalRequestStateEnum state = ApprovalRequestStateEnum.pending,
    ApprovalRequestDecidedByEnum? decidedBy,
  }) {
    final t = now ?? DateTime.now();
    final expiresAt = t.add(remaining);
    return ApprovalRequest(
      requestId: '3f9c2a7b1d4e8f60',
      kind: ApprovalRequestKindEnum.signIn,
      agent: 'Scout',
      site: 'shop.example.com',
      loginTitle: loginTitle,
      createdAt: expiresAt.subtract(const Duration(minutes: 5)),
      expiresAt: expiresAt,
      state: state,
      decidedAt: state == ApprovalRequestStateEnum.pending ? null : t,
      decidedBy: decidedBy,
    );
  }

  /// An agent asking to text someone new.
  static ApprovalRequest smsContact({DateTime? now}) {
    final t = now ?? DateTime.now();
    final expiresAt = t.add(const Duration(minutes: 4, seconds: 40));
    return ApprovalRequest(
      requestId: 'b7c8d9e0f1a2b3c4',
      kind: ApprovalRequestKindEnum.smsContact,
      agent: 'Ava',
      site: '+12045550150',
      loginTitle: null,
      smsContact: ApprovalRequestSmsContact(
        phone: '+12045550150',
        name: 'Sam',
        reason: "The owner asked me to confirm Tuesday's dinner with Sam.",
      ),
      createdAt: expiresAt.subtract(const Duration(minutes: 5)),
      expiresAt: expiresAt,
      state: ApprovalRequestStateEnum.pending,
    );
  }

  /// An agent asking to call an API, with the hour and always on offer
  /// unless [allowed] says otherwise.
  static ApprovalRequest apiCall({
    DateTime? now,
    List<ApprovalRequestAllowedDecisionsEnum> allowed = const [
      ApprovalRequestAllowedDecisionsEnum.once,
      ApprovalRequestAllowedDecisionsEnum.timed,
      ApprovalRequestAllowedDecisionsEnum.always,
      ApprovalRequestAllowedDecisionsEnum.deny,
    ],
    bool rawTruncated = false,
    bool binary = false,
    ApprovalRequestStateEnum state = ApprovalRequestStateEnum.pending,
    ApprovalRequestDecidedByEnum? decidedBy,
  }) {
    final t = now ?? DateTime.now();
    final expiresAt = t.add(const Duration(minutes: 4, seconds: 50));
    return ApprovalRequest(
      requestId: 'c1d2e3f4a5b6c7d8',
      kind: ApprovalRequestKindEnum.apiCall,
      agent: 'Scout',
      site: 'movies.example.com',
      apiCall: ApiCall(
        title: 'Update movie 123',
        apiName: 'movies',
        apiDescription: 'Movie library',
        ruleName: 'edit',
        ruleMatches: ['PUT /api/v3/movie/*'],
        method: ApiCallMethodEnum.PUT,
        path: '/api/v3/movie/123',
        query: 'moveFiles=false',
        reason: 'The owner asked me to fix the year.',
        bodyRows: [
          ApiCallBodyRowsInner(label: 'title', value: 'Heat'),
          ApiCallBodyRowsInner(label: 'year', value: '1995'),
        ],
        bodyRowsTruncated: rawTruncated,
        raw: ApiCallRaw(
          contentType: binary ? 'application/octet-stream' : 'application/json',
          sizeBytes: rawTruncated ? 20000 : 31,
          truncated: rawTruncated,
          binary: binary,
          text: binary ? null : '{"title":"Heat","year":1995}',
        ),
      ),
      allowedDecisions: allowed,
      timedSeconds: allowed.contains(ApprovalRequestAllowedDecisionsEnum.timed)
          ? 3600
          : null,
      createdAt: expiresAt.subtract(const Duration(minutes: 5)),
      expiresAt: expiresAt,
      state: state,
      decidedAt: state == ApprovalRequestStateEnum.pending ? null : t,
      decidedBy: decidedBy,
    );
  }

  /// A grant being changed. By default it points the key at a new host;
  /// with [onlyForward] only the headers an agent may send change.
  static ApprovalRequest grantChange({
    DateTime? now,
    bool onlyForward = false,
  }) {
    final t = now ?? DateTime.now();
    final expiresAt = t.add(const Duration(minutes: 4, seconds: 50));
    GrantSnapshot snap({
      required String host,
      List<String> forward = const [],
    }) => GrantSnapshot(
      description: 'Movie library',
      upstream: 'https://$host',
      upstreamHost: host,
      secretRef: 'op://Agents/Movies/api key',
      auth: 'X-Api-Key header',
      agents: ['research'],
      forward: forward,
      rules: [
        GrantSnapshotRulesInner(
          name: 'read',
          matches: ['GET /api/v3/**'],
          longest: GrantSnapshotRulesInnerLongestEnum.timed,
        ),
      ],
    );
    final after = onlyForward
        ? snap(host: 'movies.example.com:7878', forward: ['If-Match'])
        : snap(host: 'movies.example.net:7878');
    return ApprovalRequest(
      requestId: 'e5f6a7b8c9d0e1f2',
      kind: ApprovalRequestKindEnum.grantChange,
      agent: 'admin page',
      site: onlyForward ? 'movies.example.com' : 'movies.example.net',
      grantChange: GrantChange(
        change: GrantChangeChangeEnum.changed,
        grantName: 'movies',
        before: snap(host: 'movies.example.com:7878'),
        after: after,
      ),
      allowedDecisions: const [
        ApprovalRequestAllowedDecisionsEnum.once,
        ApprovalRequestAllowedDecisionsEnum.deny,
      ],
      createdAt: expiresAt.subtract(const Duration(minutes: 5)),
      expiresAt: expiresAt,
      state: ApprovalRequestStateEnum.pending,
    );
  }
}

/// A decider that waits a moment and returns a fixed outcome, or the natural
/// outcome for the decision when [fixed] is null.
class FakeDecider {
  FakeDecider({this.fixed, this.delay = const Duration(milliseconds: 700)});

  final DecisionOutcome? fixed;
  final Duration delay;
  final decisions = <Decision>[];

  Future<DecisionOutcome> call(Decision decision) async {
    decisions.add(decision);
    await Future<void>.delayed(delay);
    return fixed ??
        switch (decision) {
          Decision.deny => const Denied(),
          _ => Approved(decision),
        };
  }
}
