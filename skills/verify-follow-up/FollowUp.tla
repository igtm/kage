---- MODULE FollowUp ----
EXTENDS Naturals, Sequences

CONSTANT KeepReservation

Workers == {1, 2}
\* Two normalized outputs the provider might use for the same factual change.
Keys == {"price-drop", "price-now-30000"}

VARIABLES worker, phase, due, revision, snapshot, key, reserved, posts, lost, stale

vars == <<worker, phase, due, revision, snapshot, key, reserved, posts, lost, stale>>

Init ==
    /\ worker = 0
    /\ phase = "idle"
    /\ due = TRUE
    /\ revision = 0
    /\ snapshot = 0
    /\ key = ""
    /\ reserved = {}
    /\ posts = <<>>
    /\ lost = FALSE
    /\ stale = FALSE

\* Project one SQLite revision onto whether the single modeled user post has arrived.
RecordUserMessage ==
    /\ revision = 0
    /\ revision' = 1
    /\ due' = FALSE
    /\ UNCHANGED <<worker, phase, snapshot, key, reserved, posts, lost, stale>>

WaitUntilDue ==
    /\ worker = 0
    /\ ~due
    /\ due' = TRUE
    /\ UNCHANGED <<worker, phase, revision, snapshot, key, reserved, posts, lost, stale>>

AcquireAndLoad ==
    /\ worker = 0
    /\ due
    /\ Len(posts) < 2
    /\ worker' \in Workers
    /\ phase' = "research"
    /\ snapshot' = revision
    /\ UNCHANGED <<due, revision, key, reserved, posts, lost, stale>>

Release ==
    /\ worker' = 0
    /\ phase' = "idle"
    /\ key' = ""

ProviderFailed ==
    /\ phase = "research"
    /\ Release
    /\ due' = FALSE
    /\ UNCHANGED <<revision, snapshot, reserved, posts, lost, stale>>

CompleteWithoutSend ==
    /\ phase = "research"
    /\ (snapshot # revision \/ reserved # {})
    /\ Release
    /\ due' = FALSE
    /\ UNCHANGED <<revision, snapshot, reserved, posts, lost, stale>>

ReserveAndCommit ==
    /\ phase = "research"
    /\ snapshot = revision
    /\ key' \in Keys \ reserved
    /\ phase' = "committed"
    /\ reserved' = IF KeepReservation THEN reserved \cup {key'} ELSE reserved
    /\ due' = FALSE
    /\ UNCHANGED <<worker, revision, snapshot, posts, lost, stale>>

SendAccepted ==
    /\ phase = "committed"
    /\ posts' = Append(posts, key)
    /\ stale' = (stale \/ revision # snapshot)
    /\ Release
    /\ UNCHANGED <<due, revision, snapshot, reserved, lost>>

CrashBeforeSendOrDefinitelyRejected ==
    /\ phase = "committed"
    /\ lost' = (lost \/ key \in reserved)
    /\ Release
    /\ UNCHANGED <<due, revision, snapshot, reserved, posts, stale>>

Next ==
    \/ RecordUserMessage
    \/ WaitUntilDue
    \/ AcquireAndLoad
    \/ ProviderFailed
    \/ CompleteWithoutSend
    \/ ReserveAndCommit
    \/ SendAccepted
    \/ CrashBeforeSendOrDefinitelyRejected
    \/ UNCHANGED vars

OneSendPerKey == IF Len(posts) = 2 THEN posts[1] # posts[2] ELSE TRUE

OneSendPerFactualChange == Len(posts) <= 1
NoStaleNotice == ~stale
NoNoticeConsumedWithoutDelivery == ~lost

====
