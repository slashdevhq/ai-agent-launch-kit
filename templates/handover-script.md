# Handover script

Edit the words to sound like you. Keep the promises as small as they are here.

## What the agent says

**Customer asks for a person, during opening hours**
> Of course. I'm passing you to [team] now, with what you've told me so far, so you don't have to repeat it. They usually answer within [time you really keep].

**Customer asks for a person, outside opening hours**
> Of course. Nobody is at their desk right now. We open at [time]. What's the best phone number or email to reach you? I'll pass on your message.

**Customer is upset**
> I'm sorry this happened. I'd like a person to look at it. I'm passing this to [team] now.

**Customer wants a refund or an exception**
> I can't decide that, so I'm asking a person who can. They'll look at [order or visit] and reply by [time you really keep].

**The agent doesn't know**
> I don't want to guess. I'll ask a person and they'll get back to you.

**There may be danger**
> If anyone may be in danger, please call emergency services now.

Never say "I'll make sure", "you'll get your money back" or "this has been fixed" unless a person has confirmed it.

## What the person receives

```text
Customer:          [name, and whether they are logged in]
Reach them by:     [channel, and phone or email]
What they want:    [one sentence, in their own words]
Why it's with you: [asked for a person / upset / refund / agent unsure / other]
Already tried:     [what the agent did, and what it was refused]
Waiting for a yes: [approval ID, if any]
Promised so far:   [what the agent told them, including any time]
Full conversation: [link]
```

## Check it works

- [ ] We tested it from a customer's phone, not from the admin screen
- [ ] The message arrives where someone is looking
- [ ] The agent stops replying once a person joins
- [ ] If nobody picks it up within [time], someone else is told
- [ ] It works at 10 pm on a Sunday
