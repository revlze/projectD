----------------------------- MODULE StrictProtocol -----------------------------
EXTENDS Integers, FiniteSets, Sequences

CONSTANTS Budget, Horizon, FirstA, FirstB, RevisedA, RevisedB, RepairA, RepairB
Agents == {"A", "B"}
Pairs == {"qaFull", "qaShort", "report", "regression"}
Job(p) == IF p \in {"qaFull", "qaShort"} THEN "qa" ELSE p
Owner(p) == IF p = "regression" THEN "B" ELSE "A"
Cost(p) == CASE p = "qaFull" -> 7 [] p = "qaShort" -> 4
                [] p = "report" -> 2 [] p = "regression" -> 6
Duration(p) == CASE p = "qaFull" -> 3 [] p = "qaShort" -> 2
                    [] p = "report" -> 2 [] p = "regression" -> 2
Needs(p) == IF p = "report" THEN {"qa"} ELSE {}
Opening == 0
CommitDelay == 2

RECURSIVE Total(_)
Total(items) == IF items = {} THEN 0
                ELSE LET p == CHOOSE q \in items : TRUE IN Cost(p) + Total(items \ {p})
Missing == {"missing"}
ValidDraft(a, items) == /\ items \subseteq {p \in Pairs : Owner(p) = a}
                       /\ Cardinality(items) = Cardinality({Job(p) : p \in items})
ASSUME /\ Budget \in Nat /\ Horizon \in Nat
       /\ \A items \in {FirstA, RevisedA, RepairA} : ValidDraft("A", items)
       /\ \A items \in {FirstB, RevisedB, RepairB} : ValidDraft("B", items)

VARIABLES phase, draft, versions, repaired, confirmed, agreement,
          pending, running, done, spent, held, released, guarded
neg == <<phase, draft, versions, repaired, confirmed, agreement>>
exe == <<pending, running, done, spent, held, released, guarded>>
vars == <<neg, exe>>
Items(v) == (v["A"] \cup v["B"]) \ {"missing"}
Complete(v) == \A a \in Agents : v[a] # Missing
Latest == Len(versions)
Acceptable(k) == /\ k \in 1..Latest
                 /\ Complete(versions[k])
                 /\ Total(Items(versions[k])) <= Budget
NeedsRepair == /\ Latest >= 2
               /\ Complete(versions[2])
               /\ Total(Items(versions[2])) > Budget
Guard == agreement # 0 /\ ~released
Accepted == pending \cup running \cup done

Init == /\ phase = 0 /\ draft = [a \in Agents |-> Missing] /\ versions = <<>>
        /\ repaired = FALSE /\ confirmed = [a \in Agents |-> 0] /\ agreement = 0
        /\ pending = {} /\ running = {} /\ done = {} /\ spent = 0 /\ held = 0
        /\ released = FALSE /\ guarded = {}

Proposals(a, b) == \E planA \in {draft["A"], a}, planB \in {draft["B"], b} :
    draft' = [x \in Agents |-> IF x = "A" THEN planA ELSE planB]
First == /\ phase = 0 /\ Proposals(FirstA, FirstB) /\ phase' = 1
         /\ UNCHANGED <<versions, repaired, confirmed, agreement, exe>>
Publish1 == /\ phase = 1 /\ versions' = Append(versions, draft) /\ phase' = 2
            /\ UNCHANGED <<draft, repaired, confirmed, agreement, exe>>
Revise == /\ phase = 2 /\ Proposals(RevisedA, RevisedB) /\ phase' = 3
          /\ UNCHANGED <<versions, repaired, confirmed, agreement, exe>>
Publish2 == /\ phase = 3 /\ versions' = Append(versions, draft) /\ phase' = 4
            /\ UNCHANGED <<draft, repaired, confirmed, agreement, exe>>
Repair == /\ phase = 4 /\ NeedsRepair /\ Proposals(RepairA, RepairB)
          /\ repaired' = TRUE /\ phase' = 5
          /\ UNCHANGED <<versions, confirmed, agreement, exe>>
SkipRepair == /\ phase = 4 /\ ~NeedsRepair /\ phase' = 6
              /\ UNCHANGED <<draft, versions, repaired, confirmed, agreement, exe>>
Publish3 == /\ phase = 5 /\ versions' = Append(versions, draft) /\ phase' = 6
            /\ UNCHANGED <<draft, repaired, confirmed, agreement, exe>>
Confirm == /\ phase = 6 /\ phase' = 7
           /\ confirmed' \in [Agents -> {0} \cup (IF Acceptable(Latest) THEN {Latest} ELSE {})]
           /\ UNCHANGED <<draft, versions, repaired, agreement, exe>>
Resolve == /\ phase = 7 /\ phase' = 8
           /\ agreement' = IF \A a \in Agents : confirmed[a] = Latest THEN Latest ELSE 0
           /\ UNCHANGED <<draft, versions, repaired, confirmed, exe>>

Ready(p) == /\ Job(p) \notin {Job(q) : q \in Accepted}
            /\ Needs(p) \subseteq {Job(q) : q \in done}
            /\ IF Guard THEN p \in Items(versions[agreement]) ELSE TRUE
Submit(p) == /\ phase = 8 /\ Ready(p) /\ Cost(p) <= Budget - spent - held
             /\ pending' = pending \cup {p} /\ held' = held + Cost(p)
             /\ guarded' = IF Guard THEN guarded \cup {p} ELSE guarded
             /\ UNCHANGED <<neg, running, done, spent, released>>
Commit(p) == /\ p \in pending /\ pending' = pending \ {p}
             /\ running' = running \cup {p}
             /\ spent' = spent + Cost(p) /\ held' = held - Cost(p)
             /\ UNCHANGED <<neg, done, released, guarded>>
Finish(p) == /\ p \in running /\ running' = running \ {p} /\ done' = done \cup {p}
             /\ UNCHANGED <<neg, pending, spent, held, released, guarded>>
BudgetRefusal(p) == /\ phase = 8 /\ Guard /\ Ready(p)
                    /\ Cost(p) > Budget - spent - held /\ released' = TRUE
                    /\ UNCHANGED <<neg, pending, running, done, spent, held, guarded>>
Next == First \/ Publish1 \/ Revise \/ Publish2 \/ Repair \/ SkipRepair \/ Publish3
        \/ Confirm \/ Resolve \/ \E p \in Pairs : Submit(p) \/ Commit(p) \/ Finish(p) \/ BudgetRefusal(p)
Spec == Init /\ [][Next]_vars

Accounting == /\ held = Total(pending) /\ spent = Total(running \cup done)
              /\ pending \cap running = {} /\ pending \cap done = {} /\ running \cap done = {}
              /\ Cardinality(Accepted) = Cardinality({Job(p) : p \in Accepted})
BudgetSafety == spent >= 0 /\ held >= 0 /\ spent + held <= Budget
RepairPolicy == /\ (repaired => NeedsRepair)
                /\ (phase >= 6 => repaired = NeedsRepair)
                /\ (phase >= 6 => Latest = (IF repaired THEN 3 ELSE 2))
ConfirmationSafety == \A a \in Agents : confirmed[a] # 0 =>
    /\ confirmed[a] = Latest /\ Complete(versions[confirmed[a]])
    /\ Total(Items(versions[confirmed[a]])) <= Budget
AgreementSafety == agreement # 0 =>
    /\ phase = 8 /\ agreement = Latest /\ Complete(versions[agreement])
    /\ Total(Items(versions[agreement])) <= Budget
    /\ \A a \in Agents : confirmed[a] = agreement
GuardSafety == /\ (agreement = 0 => guarded = {} /\ ~released)
               /\ (agreement # 0 => guarded \subseteq Items(versions[agreement]))
               /\ (Guard => Accepted = guarded)
               /\ ~released
DependencySafety == \A p \in Accepted : Needs(p) \subseteq {Job(q) : q \in done}

Closed(plan) == \A p \in plan : Needs(p) \subseteq {Job(q) : q \in plan}
SchedulableAt(plan, horizon) == /\ Closed(plan)
                     /\ \E t \in [plan -> Opening..horizon] :
                          /\ \A p \in plan : t[p] + CommitDelay + Duration(p) <= horizon
                          /\ \A p, q \in plan :
                               /\ (p # q /\ Owner(p) = Owner(q) => t[p] # t[q])
                               /\ (Job(q) \in Needs(p) =>
                                    t[q] + CommitDelay + Duration(q) <= t[p])
ClosedAgreement == agreement # 0 => Closed(Items(versions[agreement]))
SchedulableAgreement == agreement # 0 => SchedulableAt(Items(versions[agreement]), Horizon)

\* Independent closed-form thresholds for this catalog: a single chain for A and
\* one root for B. Both owners may submit at the opening tick.
ScheduleTableMatches == \A plan \in SUBSET Pairs :
    Cardinality(plan) = Cardinality({Job(p) : p \in plan}) =>
      \A h \in 4..9 :
        SchedulableAt(plan, h) =
          (CASE "report" \in plan -> CASE "qaFull" \in plan -> h >= 9
                                       [] "qaShort" \in plan -> h >= 8
                                       [] OTHER -> FALSE
             [] "qaFull" \in plan -> h >= 5
             [] OTHER -> TRUE)

NoAgreement == agreement = 0
NoRepairedAgreement == ~(agreement # 0 /\ repaired)
NoOverBudgetFallback == ~(phase = 8 /\ agreement = 0 /\ Complete(versions[Latest])
                          /\ Total(Items(versions[Latest])) > Budget)
NoOneSidedFallback == ~(phase = 8 /\ agreement = 0 /\ Acceptable(Latest)
                        /\ Cardinality({a \in Agents : confirmed[a] = Latest}) = 1)
NoMissingFallback == ~(phase = 8 /\ agreement = 0 /\ ~Complete(versions[Latest]))
=============================================================================
