(define (domain push-boxes)
  (:requirements :strips :typing)
  (:types cell dir box)
  (:predicates (robot ?c - cell) (in ?b - box ?c - cell) (free ?c - cell) (next ?a ?b - cell ?d - dir))
  (:action walk
    :parameters (?a ?b - cell ?d - dir)
    :precondition (and (robot ?a) (free ?b) (next ?a ?b ?d))
    :effect (and (robot ?b) (not (robot ?a))))
  (:action shove
    :parameters (?r ?c ?t - cell ?d - dir ?b - box)
    :precondition (and (robot ?r) (in ?b ?c) (free ?t) (next ?r ?c ?d) (next ?c ?t ?d))
    :effect (and (robot ?c) (not (robot ?r)) (in ?b ?t) (not (in ?b ?c)) (free ?c) (not (free ?t)))))
