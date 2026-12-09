import '../api/vouch_api_client.dart';
import '../model/decision.dart';
import '../sms/phone_format.dart';
import '../text/shown_text.dart';

/// Wording shared by every screen that names what a request asks for.
extension RequestKind on ApprovalRequest {
  /// The agent's name, site and login title as the phone shows them:
  /// anything hidden or out of place is marked, never trusted.
  String get shownAgent => ShownText.oneLine(agent);
  String get shownSite => ShownText.host(site);
  String? get shownLoginTitle =>
      loginTitle == null ? null : ShownText.oneLine(loginTitle!);

  /// The reason an agent gave for texting someone new.
  String? get shownReason =>
      smsContact == null ? null : ShownText.oneLine(smsContact!.reason);

  /// An agent asking to text someone new.
  bool get isSmsContact =>
      kind == ApprovalRequestKindEnum.smsContact && smsContact != null;

  /// The number the agent wants to text, as people read it. This, not the
  /// name the agent chose, is what approving permits.
  String get shownNumber =>
      ShownText.oneLine(formatPhone(smsContact?.phone ?? site));

  /// The name the agent gave the contact, or null when it gave none.
  String? get shownContactName {
    final name = smsContact?.name;
    if (name == null || name.trim().isEmpty) return null;
    return ShownText.oneLine(name);
  }

  /// An agent asking to call an API with a key it never sees.
  bool get isApiCall =>
      kind == ApprovalRequestKindEnum.apiCall && apiCall != null;

  /// The API's name, and the method and path, as the phone shows them.
  String get shownApiName => ShownText.oneLine(apiCall?.apiName ?? '');
  String get shownEndpoint {
    final a = apiCall;
    if (a == null) return '';
    final q = a.query;
    return ShownText.oneLine(
      '${a.method.toJson()} ${a.path}${q == null ? '' : '?$q'}',
    );
  }

  /// Someone changing a grant: which API an agent may call, and where its
  /// key is sent.
  bool get isGrantChange =>
      kind == ApprovalRequestKindEnum.grantChange && grantChange != null;

  /// "add", "change", "remove".
  String get grantVerb => switch (grantChange?.change) {
    GrantChangeChangeEnum.added => 'add',
    GrantChangeChangeEnum.removed => 'remove',
    _ => 'change',
  };

  /// The grant's name as the phone shows it.
  String get shownGrantName => ShownText.oneLine(grantChange?.grantName ?? '');

  /// The host the grant's key goes to once the change takes effect (or went
  /// to, for a removal), with its port when it has one.
  String get shownKeyHost {
    final s = grantChange?.after ?? grantChange?.before;
    return s == null ? shownSite : ShownText.host(s.upstreamHost);
  }

  /// The host the key went to before, when a change moves it elsewhere.
  String? get shownOldKeyHost {
    final b = grantChange?.before;
    final a = grantChange?.after;
    if (b == null || a == null || b.upstreamHost == a.upstreamHost) return null;
    return ShownText.host(b.upstreamHost);
  }

  /// "text (204) 555-0150", "sign in to shop.example.com", ...: what
  /// approving allows. Always the number: the agent chooses the name, and
  /// could make it look like another number.
  String get allows => isSmsContact
      ? 'text $shownNumber'
      : isGrantChange
      ? '$grantVerb the grant $shownGrantName'
      : isApiCall
      ? 'send $shownEndpoint to $shownApiName'
      : 'sign in to $shownSite';

  /// The buttons to offer, in the server's order, Deny last. A server older
  /// than API 0.5.0 sends no list: then what it allowed before.
  List<Decision> get offered {
    final from = allowedDecisions.isNotEmpty
        ? [
            for (final d in allowedDecisions)
              switch (d) {
                ApprovalRequestAllowedDecisionsEnum.once => Decision.once,
                ApprovalRequestAllowedDecisionsEnum.timed => Decision.timed,
                ApprovalRequestAllowedDecisionsEnum.always => Decision.always,
                _ => Decision.deny,
              },
          ]
        : isSmsContact
        ? const [Decision.once, Decision.deny]
        : const [Decision.once, Decision.always, Decision.deny];
    // A timed approval without a length would not say what it allows.
    return [
      for (final d in from)
        if (d != Decision.deny &&
            !(d == Decision.timed && timedSeconds == null))
          d,
      Decision.deny,
    ];
  }

  /// "1 hour", "30 minutes": how long a timed approval lasts.
  String get timedLength => describeLength(timedSeconds ?? 0);
}

/// [seconds] in the largest whole unit that fits it exactly.
String describeLength(int seconds) {
  String unit(int n, String one) => n == 1 ? '1 $one' : '$n ${one}s';
  if (seconds > 0 && seconds % 86400 == 0) return unit(seconds ~/ 86400, 'day');
  if (seconds > 0 && seconds % 3600 == 0) return unit(seconds ~/ 3600, 'hour');
  if (seconds > 0 && seconds % 60 == 0) return unit(seconds ~/ 60, 'minute');
  return unit(seconds, 'second');
}

/// A button's words. "Approve" for an SMS contact, which approving permits
/// until removed, and a grant change, which it makes: "once" would mislead.
String decisionLabel(ApprovalRequest r, Decision d) => switch (d) {
  Decision.once =>
    r.isSmsContact || r.isGrantChange ? 'Approve' : 'Approve once',
  Decision.timed => 'Allow for ${r.timedLength}',
  Decision.always => 'Always allow',
  Decision.deny => 'Deny',
};
