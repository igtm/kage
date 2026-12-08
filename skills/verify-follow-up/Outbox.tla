---- MODULE Outbox ----
EXTENDS Naturals, Sequences

CONSTANT CheckGeneration
Keys == {"price-drop", "price-now-30000"}

VARIABLES phase, generation, snapshot, key, sent, uncertain, posts, staleClaim
vars == <<phase, generation, snapshot, key, sent, uncertain, posts, staleClaim>>

Init ==
    /\ phase = "idle"
    /\ generation = 0
    /\ snapshot = 0
    /\ key = ""
    /\ sent = {}
    /\ uncertain = {}
    /\ posts = <<>>
    /\ staleClaim = FALSE

NewPost ==
    /\ generation = 0
    /\ generation' = 1
    /\ UNCHANGED <<phase, snapshot, key, sent, uncertain, posts, staleClaim>>

StartResearch ==
    /\ phase = "idle"
    /\ Len(posts) < 2
    /\ phase' = "research"
    /\ snapshot' = generation
    /\ UNCHANGED <<generation, key, sent, uncertain, posts, staleClaim>>

Queue ==
    /\ phase = "research"
    /\ snapshot = generation
    /\ key' \in Keys \ (sent \cup uncertain)
    /\ phase' = "queued"
    /\ UNCHANGED <<generation, snapshot, sent, uncertain, posts, staleClaim>>

DropResearch ==
    /\ phase = "research"
    /\ phase' = "idle"
    /\ UNCHANGED <<generation, snapshot, key, sent, uncertain, posts, staleClaim>>

RestartBeforeClaim == phase = "queued" /\ UNCHANGED vars

Cancel ==
    /\ phase = "queued"
    /\ snapshot # generation
    /\ phase' = "idle"
    /\ key' = ""
    /\ UNCHANGED <<generation, snapshot, sent, uncertain, posts, staleClaim>>

Claim ==
    /\ phase = "queued"
    /\ (~CheckGeneration \/ snapshot = generation)
    /\ phase' = "claimed"
    /\ staleClaim' = (staleClaim \/ snapshot # generation)
    /\ UNCHANGED <<generation, snapshot, key, sent, uncertain, posts>>

RateLimitedAndDueAgain ==
    /\ phase = "claimed"
    /\ phase' = "queued"
    /\ UNCHANGED <<generation, snapshot, key, sent, uncertain, posts, staleClaim>>

Finish == phase' = "idle" /\ key' = ""

Accepted ==
    /\ phase = "claimed"
    /\ Finish
    /\ posts' = Append(posts, key)
    /\ sent' = sent \cup {key}
    /\ UNCHANGED <<generation, snapshot, uncertain, staleClaim>>

UncertainOrInterrupted ==
    /\ phase = "claimed"
    /\ Finish
    /\ posts' \in {posts, Append(posts, key)}
    /\ uncertain' = uncertain \cup {key}
    /\ UNCHANGED <<generation, snapshot, sent, staleClaim>>

PermanentlyRejected ==
    /\ phase = "claimed"
    /\ Finish
    /\ UNCHANGED <<generation, snapshot, sent, uncertain, posts, staleClaim>>

Next ==
    \/ NewPost
    \/ StartResearch
    \/ Queue
    \/ DropResearch
    \/ RestartBeforeClaim
    \/ Cancel
    \/ Claim
    \/ RateLimitedAndDueAgain
    \/ Accepted
    \/ UncertainOrInterrupted
    \/ PermanentlyRejected
    \/ UNCHANGED vars

FreshAtClaim == ~staleClaim
OneSendPerKey == IF Len(posts) = 2 THEN posts[1] # posts[2] ELSE TRUE
OneSendPerFactualChange == Len(posts) <= 1

====
