---- MODULE Outbox ----
EXTENDS Naturals, Sequences

CONSTANTS CheckGeneration, MatchFact, OrderConversation
Keys == {"price-drop", "price-now-30000"}

VARIABLES phase, generation, snapshot, key, sent, uncertain, posts, staleClaim, handledFact, staleDelivery
vars == <<phase, generation, snapshot, key, sent, uncertain, posts, staleClaim, handledFact, staleDelivery>>

Init ==
    /\ phase = "idle"
    /\ generation = 0
    /\ snapshot = 0
    /\ key = ""
    /\ sent = {}
    /\ uncertain = {}
    /\ posts = <<>>
    /\ staleClaim = FALSE
    /\ handledFact = FALSE
    /\ staleDelivery = FALSE

NewPost ==
    /\ generation = 0
    /\ (~OrderConversation \/ phase # "claimed")
    /\ generation' = 1
    /\ UNCHANGED <<phase, snapshot, key, sent, uncertain, posts, staleClaim, handledFact, staleDelivery>>

StartResearch ==
    /\ phase = "idle"
    /\ Len(posts) < 2
    /\ phase' = "research"
    /\ snapshot' = generation
    /\ UNCHANGED <<generation, key, sent, uncertain, posts, staleClaim, handledFact, staleDelivery>>

Queue ==
    /\ phase = "research"
    /\ snapshot = generation
    /\ key' \in Keys \ (sent \cup uncertain)
    /\ (~MatchFact \/ ~handledFact)
    /\ phase' = "queued"
    /\ UNCHANGED <<generation, snapshot, sent, uncertain, posts, staleClaim, handledFact, staleDelivery>>

DropResearch ==
    /\ phase = "research"
    /\ phase' = "idle"
    /\ UNCHANGED <<generation, snapshot, key, sent, uncertain, posts, staleClaim, handledFact, staleDelivery>>

RestartBeforeClaim == phase = "queued" /\ UNCHANGED vars

Cancel ==
    /\ phase = "queued"
    /\ snapshot # generation
    /\ phase' = "idle"
    /\ key' = ""
    /\ UNCHANGED <<generation, snapshot, sent, uncertain, posts, staleClaim, handledFact, staleDelivery>>

Claim ==
    /\ phase = "queued"
    /\ (~CheckGeneration \/ snapshot = generation)
    /\ phase' = "claimed"
    /\ staleClaim' = (staleClaim \/ snapshot # generation)
    /\ UNCHANGED <<generation, snapshot, key, sent, uncertain, posts, handledFact, staleDelivery>>

RateLimitedAndDueAgain ==
    /\ phase = "claimed"
    /\ phase' = "queued"
    /\ UNCHANGED <<generation, snapshot, key, sent, uncertain, posts, staleClaim, handledFact, staleDelivery>>

Finish == phase' = "idle" /\ key' = ""

Accepted ==
    /\ phase = "claimed"
    /\ Finish
    /\ posts' = Append(posts, key)
    /\ sent' = sent \cup {key}
    /\ handledFact' = TRUE
    /\ staleDelivery' = (staleDelivery \/ snapshot # generation)
    /\ UNCHANGED <<generation, snapshot, uncertain, staleClaim>>

UncertainOrInterrupted ==
    /\ phase = "claimed"
    /\ Finish
    /\ posts' \in {posts, Append(posts, key)}
    /\ uncertain' = uncertain \cup {key}
    /\ handledFact' = TRUE
    /\ UNCHANGED <<generation, snapshot, sent, staleClaim, staleDelivery>>

PermanentlyRejected ==
    /\ phase = "claimed"
    /\ Finish
    /\ UNCHANGED <<generation, snapshot, sent, uncertain, posts, staleClaim, handledFact, staleDelivery>>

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
FreshAtDelivery == ~staleDelivery
OneSendPerKey == IF Len(posts) = 2 THEN posts[1] # posts[2] ELSE TRUE
OneSendPerFactualChange == Len(posts) <= 1

====
