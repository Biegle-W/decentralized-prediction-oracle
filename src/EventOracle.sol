// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

import {JurorRegistry} from "./JurorRegistry.sol";

/// @title EventOracle
/// @notice Decides real world Yes/No questions in two layers.
/// Layer 1: an LLM resolver reads the evidence and signs an answer with its private key. Anyone
/// may send the signed answer to this contract, which checks that the resolver really signed it.
/// If nobody disputes the answer during the challenge window, it stands. An answer below 70%
/// confidence must be sent as Unresolved, which escalates the case to Layer 2.
/// Layer 2: a dispute (which pays a bond) or an escalation books a jury draw on a future block.
/// Once that block exists, anyone may draw 10 different verified jurors into two panels of 5.
/// Jurors vote in two steps (commit, then reveal), one person, one vote. An answer is certified
/// only if at least 4 of 5 jurors in each panel reveal it.
/// If the panels do not certify, the burden of proof decides: a disputed case keeps the LLM
/// answer (the dispute must win to change it), while an escalated case, where the LLM itself was
/// unsure, ends Unresolved. A dispute that wins gets its bond back; a dispute that fails loses its
/// bond to the juror fund.
contract EventOracle {
    enum Answer { Unresolved, Yes, No }
    enum Phase { BeforeCutoff, Proposal, Challenge, Commit, Reveal, Ready, Finalized }
    enum Reason { Pending, NoProposal, LLMUnchallenged, PanelAgreement, InsufficientReveals, NoPanelAgreement }
    enum BondStatus { None, Pending, Refundable, Claimed, Forfeited }

    struct LLMProposal {
        Answer answer;
        uint8 confidence;
        bytes32 evidenceDigest;
        bytes32 attestation; // keccak256(modelId, promptHash, evidenceDigest, transcriptHash)
        string modelId;
        string reportURI;
        address signer; // the address that signed the proposal (always the resolver)
    }

    struct Case {
        string question;
        string rules;
        uint256 cutoff;
        uint256 proposalEnd;
        uint256 challengeEnd;
        uint256 commitEnd;
        uint256 revealEnd;
        uint32 window;
        bool proposed;
        LLMProposal llm;
        bool escalated;
        address disputer;
        string disputeSource;
        bytes32 disputeHash;
        bool finalized;
        Answer outcome;
        Reason reason;
        uint256 bond; // wei paid by the disputer
        BondStatus bondStatus;
        uint256 drawBlock; // the jury is drawn from this block's hash
        bool juryDrawn;
    }

    uint8 private constant PANEL_SIZE = 5;
    uint8 private constant JURY_SIZE = 10;
    uint8 private constant CERTIFY = 4;
    uint8 private constant MIN_CONFIDENCE = 70;
    /// @dev The largest `s` value a valid signature may use (half of a fixed number from Ethereum's
    /// signature method). A signature with a larger `s` is rejected (see _recover).
    uint256 private constant HALF_ORDER = 0x7FFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF5D576E7357A4501DDFE92F46681B20A0;

    /// @notice The bond a disputer must pay with a dispute.
    uint256 public constant DISPUTE_BOND = 0.1 ether;

    /// @notice How many registered jurors a case's jury is drawn from. It is fixed when the case
    /// is disputed or escalated, so people registered later (for example the disputer) can never
    /// be drawn for that case. The registry only ever grows, so the first n jurors stay the same.
    mapping(uint256 => uint256) public juryPoolSize;

    /// @notice The last moment a case's jury can be drawn, set once when the case is disputed or
    /// escalated (one phase window later). If nobody draws the jury in time, the case becomes Ready
    /// and settles with no votes: a disputed case keeps the LLM answer (the dispute did not win)
    /// and an escalated case ends Unresolved, so the money is never stuck.
    mapping(uint256 => uint256) public drawDeadline;

    // Signed messages follow the EIP-712 standard: a fixed "domain" (contract name, version,
    // chain and address) plus the proposal fields, so a signature cannot be reused elsewhere.
    bytes32 public constant DOMAIN_TYPEHASH =
        keccak256("EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)");
    bytes32 public constant LLM_PROPOSAL_TYPEHASH = keccak256(
        "LLMProposal(uint256 caseId,uint8 answer,uint8 confidence,bytes32 evidenceDigest,bytes32 attestation,bytes32 modelIdHash,bytes32 reportURIHash)"
    );

    JurorRegistry public immutable registry;
    address public immutable resolver;

    uint256 public caseCount;
    /// @notice Bonds lost by failed disputes. In this prototype they stay locked in the contract;
    /// paying jurors from this fund is future work.
    uint256 public jurorFund;
    mapping(uint256 => Case) private cases;
    mapping(uint256 => address[10]) private drawn;
    mapping(uint256 => mapping(address => uint8)) public panelOf;
    mapping(uint256 => mapping(address => bytes32)) public commitments;
    mapping(uint256 => mapping(address => bool)) public revealed;
    mapping(uint256 => mapping(uint8 => uint256[3])) private counts; // [panel][answer] => votes

    event CaseCreated(uint256 indexed id, address indexed creator);
    event LLMProposed(uint256 indexed id, Answer answer, uint8 confidence, bytes32 attestation, address signer);
    event Escalated(uint256 indexed id);
    event Disputed(uint256 indexed id, address indexed disputer, bytes32 evidenceHash);
    event JuryDrawPending(uint256 indexed id, uint256 drawBlock);
    event JurorsDrawn(uint256 indexed id, address[10] jurors);
    event VoteCommitted(uint256 indexed id, address indexed voter, uint8 panel);
    event VoteRevealed(uint256 indexed id, address indexed voter, uint8 panel, Answer answer);
    event Resolved(uint256 indexed id, Answer outcome, Reason reason);
    event BondClaimed(uint256 indexed id, address indexed disputer, uint256 amount);
    event BondForfeited(uint256 indexed id, uint256 amount);

    constructor(address registry_, address resolver_) {
        require(registry_ != address(0) && resolver_ != address(0), "Invalid setup");
        registry = JurorRegistry(registry_);
        resolver = resolver_;
    }

    function createCase(string calldata question, string calldata rules, uint256 cutoff, uint32 window) external returns (uint256 id) {
        require(bytes(question).length != 0 && bytes(rules).length != 0, "Missing rules");
        require(cutoff <= block.timestamp + 365 days && window > 0 && window <= 7 days, "Invalid timing");
        require(cutoff + window > block.timestamp, "Proposal expired");
        id = ++caseCount;
        Case storage c = cases[id];
        c.question = question;
        c.rules = rules;
        c.cutoff = cutoff;
        c.proposalEnd = cutoff + window;
        c.window = window;
        emit CaseCreated(id, msg.sender);
    }

    function getCase(uint256 id) external view returns (Case memory) {
        require(id != 0 && id <= caseCount, "Unknown case");
        return cases[id];
    }

    function jurorsOf(uint256 id) external view returns (address[10] memory) {
        return drawn[id];
    }

    /// @dev A disputed or escalated case reports Commit while its jury draw is still pending, and
    /// Ready if the draw deadline passes with no jury.
    function phase(uint256 id) public view returns (Phase) {
        require(id != 0 && id <= caseCount, "Unknown case");
        Case storage c = cases[id];
        if (c.finalized) return Phase.Finalized;
        if (block.timestamp < c.cutoff) return Phase.BeforeCutoff;
        if (!c.proposed) return block.timestamp < c.proposalEnd ? Phase.Proposal : Phase.Ready;
        if (!c.escalated && c.disputer == address(0)) return block.timestamp < c.challengeEnd ? Phase.Challenge : Phase.Ready;
        if (!c.juryDrawn) return block.timestamp < drawDeadline[id] ? Phase.Commit : Phase.Ready;
        if (block.timestamp < c.commitEnd) return Phase.Commit;
        if (block.timestamp < c.revealEnd) return Phase.Reveal;
        return Phase.Ready;
    }

    function domainSeparator() public view returns (bytes32) {
        return keccak256(
            abi.encode(DOMAIN_TYPEHASH, keccak256("EventOracle"), keccak256("1"), block.chainid, address(this))
        );
    }

    /// @notice The message hash the resolver signs for a proposal.
    function proposalDigest(
        uint256 id,
        Answer answer,
        uint8 confidence,
        bytes32 evidenceDigest,
        bytes32 attestation,
        string calldata modelId,
        string calldata reportURI
    ) public view returns (bytes32) {
        bytes32 structHash = keccak256(
            abi.encode(
                LLM_PROPOSAL_TYPEHASH,
                id,
                answer,
                confidence,
                evidenceDigest,
                attestation,
                keccak256(bytes(modelId)),
                keccak256(bytes(reportURI))
            )
        );
        return keccak256(abi.encodePacked("\x19\x01", domainSeparator(), structHash));
    }

    /// @notice Layer 1: records the LLM resolver's signed answer. Anyone may send it, but it is
    /// accepted only if the resolver's key signed exactly these fields.
    /// @dev `Answer.Unresolved` means the resolver is not sure enough: the case skips the challenge
    /// window and goes to jurors. A Yes or No below 70% confidence is rejected, so an unsure answer
    /// can never stand without jurors.
    function proposeLLM(
        uint256 id,
        Answer answer,
        uint8 confidence,
        bytes32 evidenceDigest,
        bytes32 attestation,
        string calldata modelId,
        string calldata reportURI,
        bytes calldata signature
    ) external {
        require(phase(id) == Phase.Proposal, "Wrong phase");
        require(
            confidence <= 100 && evidenceDigest != 0 && attestation != 0 && bytes(modelId).length != 0
                && bytes(reportURI).length != 0,
            "Invalid proposal"
        );
        require(answer == Answer.Unresolved || confidence >= MIN_CONFIDENCE, "Low confidence must escalate");
        bytes32 digest = proposalDigest(id, answer, confidence, evidenceDigest, attestation, modelId, reportURI);
        address signer = _recover(digest, signature);
        require(signer == resolver, "Bad resolver signature");
        // Every answer must be open to a jury check, so a proposal needs a full jury available.
        // Without one the case gets no proposal and ends Unresolved, and every stake is refunded.
        require(registry.jurorCount() >= JURY_SIZE, "Not enough jurors");

        Case storage c = cases[id];
        c.proposed = true;
        c.llm = LLMProposal(answer, confidence, evidenceDigest, attestation, modelId, reportURI, signer);
        emit LLMProposed(id, answer, confidence, attestation, signer);
        if (answer == Answer.Unresolved) {
            c.escalated = true;
            emit Escalated(id);
            _scheduleDraw(c, id);
        } else {
            c.challengeEnd = block.timestamp + c.window;
        }
    }

    /// @notice Disputes the LLM answer with counter evidence and pays DISPUTE_BOND. The resolver,
    /// the identity verifier and registered jurors may not dispute. The jury is drawn later by `drawJury`.
    function dispute(uint256 id, string calldata source, bytes32 evidenceHash) external payable {
        require(phase(id) == Phase.Challenge, "Wrong phase");
        require(msg.sender != resolver, "Resolver cannot dispute");
        require(msg.sender != registry.registrar(), "Verifier cannot dispute");
        require(!registry.isJuror(msg.sender), "Jurors cannot dispute");
        require(bytes(source).length != 0 && evidenceHash != 0, "Invalid dispute");
        require(msg.value == DISPUTE_BOND, "Bond required");
        require(registry.jurorCount() >= JURY_SIZE, "Not enough jurors");
        Case storage c = cases[id];
        c.disputer = msg.sender;
        c.disputeSource = source;
        c.disputeHash = evidenceHash;
        c.bond = msg.value;
        c.bondStatus = BondStatus.Pending;
        emit Disputed(id, msg.sender, evidenceHash);
        _scheduleDraw(c, id);
    }

    /// @notice Draws the jury once the booked block exists. Anyone may call it. The caller's address
    /// does not change who is drawn, but a caller can choose when to call. The chain only remembers
    /// the last 256 block hashes; if the booked block is older than that, the draw is booked again
    /// on the next block instead, so waiting that long gives a new draw.
    function drawJury(uint256 id) external {
        require(id != 0 && id <= caseCount, "Unknown case");
        Case storage c = cases[id];
        require(c.escalated || c.disputer != address(0), "Wrong phase");
        require(!c.juryDrawn, "Jury already drawn");
        require(block.timestamp < drawDeadline[id], "Draw deadline passed");
        require(block.number > c.drawBlock, "Draw block not reached");
        bytes32 blockHash = blockhash(c.drawBlock);
        if (blockHash == 0) {
            _scheduleDraw(c, id);
            return;
        }
        c.juryDrawn = true;
        _drawJurors(id, keccak256(abi.encode(blockHash, id)));
        c.commitEnd = block.timestamp + c.window;
        c.revealEnd = c.commitEnd + c.window;
    }

    /// @notice Just the two facts a market needs to pay out. Reading only these (not the whole
    /// case with its text fields) keeps the cost of a claim small and fixed.
    function outcomeOf(uint256 id) external view returns (bool finalized, Answer outcome) {
        require(id != 0 && id <= caseCount, "Unknown case");
        Case storage c = cases[id];
        return (c.finalized, c.outcome);
    }

    function computeCommitment(uint256 id, address voter, Answer answer, bytes32 salt) public view returns (bytes32) {
        return keccak256(abi.encode(block.chainid, address(this), id, panelOf[id][voter], voter, answer, salt));
    }

    /// @notice Only jurors drawn for this case may commit; registry membership is checked again.
    function commitVote(uint256 id, bytes32 commitment) external {
        require(phase(id) == Phase.Commit, "Wrong phase");
        require(cases[id].juryDrawn, "Jury not drawn");
        uint8 panel = panelOf[id][msg.sender];
        require(panel != 0 && commitment != 0 && registry.isJuror(msg.sender), "Invalid commitment");
        require(commitments[id][msg.sender] == 0, "Already committed");
        commitments[id][msg.sender] = commitment;
        emit VoteCommitted(id, msg.sender, panel);
    }

    function revealVote(uint256 id, Answer answer, bytes32 salt) external {
        require(phase(id) == Phase.Reveal, "Wrong phase");
        uint8 panel = panelOf[id][msg.sender];
        bytes32 commitment = commitments[id][msg.sender];
        require(panel != 0 && commitment != 0 && !revealed[id][msg.sender], "Invalid reveal");
        require(commitment == computeCommitment(id, msg.sender, answer, salt), "Commitment mismatch");
        revealed[id][msg.sender] = true;
        ++counts[id][panel][uint8(answer)];
        emit VoteRevealed(id, msg.sender, panel, answer);
    }

    function tally(uint256 id, uint8 panel) public view returns (uint256 yes, uint256 no, uint256 abstain) {
        require(panel == 1 || panel == 2, "Unknown panel");
        uint256[3] storage votes = counts[id][panel];
        return (votes[1], votes[2], votes[0]);
    }

    /// @notice Settles a case once it is Ready.
    /// @dev No proposal: Unresolved (NoProposal). An undisputed LLM answer stands (LLMUnchallenged).
    /// Otherwise the two panels decide: an answer revealed by at least 4 of 5 jurors in each panel
    /// is certified (PanelAgreement), checking Yes, then No, then Unresolved (both panels abstain).
    /// If the panels do not certify (InsufficientReveals or NoPanelAgreement), a disputed case
    /// keeps the LLM answer, because a dispute must win to change it. This stops a losing trader
    /// from disputing and then needing only 2 silent jurors in one panel to force a refund. An
    /// escalated case, where the LLM itself was unsure, stays Unresolved.
    function finalize(uint256 id) external {
        require(phase(id) == Phase.Ready, "Wrong phase");
        Case storage c = cases[id];
        c.finalized = true;
        if (!c.proposed) {
            c.reason = Reason.NoProposal;
        } else if (!c.escalated && c.disputer == address(0)) {
            c.outcome = c.llm.answer;
            c.reason = Reason.LLMUnchallenged;
        } else {
            _decideByPanels(c, id);
            if (c.disputer != address(0)) _settleBond(c, id);
        }
        emit Resolved(id, c.outcome, c.reason);
    }

    /// @notice Pays the bond back to the disputer of a case whose dispute won.
    function claimBond(uint256 id) external {
        Case storage c = cases[id];
        require(msg.sender == c.disputer && c.bondStatus == BondStatus.Refundable, "Nothing to claim");
        // Update the state before sending money, so a second call made during the transfer finds
        // nothing to claim.
        c.bondStatus = BondStatus.Claimed;
        uint256 amount = c.bond;
        emit BondClaimed(id, msg.sender, amount);
        (bool ok,) = payable(msg.sender).call{value: amount}("");
        require(ok, "Transfer failed");
    }

    /// @dev Applies the two panel rule and the burden of proof (see finalize).
    function _decideByPanels(Case storage c, uint256 id) private {
        (uint256 y1, uint256 n1, uint256 a1) = tally(id, 1);
        (uint256 y2, uint256 n2, uint256 a2) = tally(id, 2);
        c.reason = Reason.PanelAgreement;
        if (y1 >= CERTIFY && y2 >= CERTIFY) {
            c.outcome = Answer.Yes;
        } else if (n1 >= CERTIFY && n2 >= CERTIFY) {
            c.outcome = Answer.No;
        } else if (a1 >= CERTIFY && a2 >= CERTIFY) {
            c.outcome = Answer.Unresolved;
        } else {
            bool tooFewReveals = y1 + n1 + a1 < CERTIFY || y2 + n2 + a2 < CERTIFY;
            c.reason = tooFewReveals ? Reason.InsufficientReveals : Reason.NoPanelAgreement;
            // Burden of proof: a disputed case keeps the LLM answer. An escalated case has
            // llm.answer == Unresolved, so it stays Unresolved.
            c.outcome = c.llm.answer;
        }
    }

    /// @dev A dispute wins only if the panels certify an answer different from the LLM answer.
    /// A winning bond can be claimed back; a losing bond goes to the juror fund.
    function _settleBond(Case storage c, uint256 id) private {
        if (c.reason == Reason.PanelAgreement && c.outcome != c.llm.answer) {
            c.bondStatus = BondStatus.Refundable;
        } else {
            c.bondStatus = BondStatus.Forfeited;
            jurorFund += c.bond;
            emit BondForfeited(id, c.bond);
        }
    }

    /// @dev Books the jury draw on the next block. Its hash does not exist yet when the dispute
    /// or escalation is sent, so the sender cannot know who will be drawn.
    function _scheduleDraw(Case storage c, uint256 id) private {
        if (juryPoolSize[id] == 0) {
            juryPoolSize[id] = registry.jurorCount();
            drawDeadline[id] = block.timestamp + c.window;
        }
        c.drawBlock = block.number + 1;
        emit JuryDrawPending(id, c.drawBlock);
    }

    /// @dev Returns the address that signed `digest`, or address(0) if the signature is not valid.
    /// A signature is 65 bytes: r (32), s (32) and v (1). v must be 27 or 28 (0 and 1 are
    /// accepted as 27 and 28). Every valid signature has a twin with a large `s` value that
    /// recovers the same signer; only the small one is accepted, so each signature has exactly one
    /// valid form.
    function _recover(bytes32 digest, bytes calldata signature) private pure returns (address) {
        if (signature.length != 65) return address(0);
        bytes32 r = bytes32(signature[0:32]);
        bytes32 s = bytes32(signature[32:64]);
        uint8 v = uint8(signature[64]);
        if (v < 27) v += 27;
        if (v != 27 && v != 28) return address(0);
        if (uint256(s) > HALF_ORDER) return address(0);
        return ecrecover(digest, v, r, s);
    }

    /// @dev Picks 10 different jurors at random from the n registered jurors.
    /// Think of a deck of n cards numbered 0 to n-1. For each pick i, choose a random card from
    /// the part of the deck not yet dealt (positions i to n-1), deal it, and move the card that was
    /// at position i into the gap. To avoid building the whole deck in memory, only the positions
    /// that have been changed are remembered (at most 10); any other position p still holds card p.
    /// The first 5 jurors form panel 1 and the next 5 panel 2. The seed comes from a future
    /// block's hash, which the block's producer could still nudge; a production system would use
    /// a fair random number service instead.
    function _drawJurors(uint256 id, bytes32 seed) private {
        uint256 n = juryPoolSize[id]; // fixed at dispute or escalation; at least JURY_SIZE
        uint256[10] memory changedPos; // positions whose card was moved
        uint256[10] memory cardAt; // the card now at changedPos[k]
        uint256 changes = 0;
        address[10] memory jurors;
        for (uint256 i; i < JURY_SIZE; ++i) {
            seed = keccak256(abi.encode(seed, i));
            uint256 j = i + uint256(seed) % (n - i);
            // Look up the cards currently at positions j and i.
            uint256 picked = j;
            uint256 cardAtI = i;
            uint256 slotJ = changes;
            for (uint256 k; k < changes; ++k) {
                if (changedPos[k] == j) {
                    picked = cardAt[k];
                    slotJ = k;
                }
                if (changedPos[k] == i) cardAtI = cardAt[k];
            }
            // Move the card from position i into position j. Position i is never read again.
            if (slotJ == changes) changedPos[changes++] = j;
            cardAt[slotJ] = cardAtI;

            address juror = registry.jurorAt(picked);
            jurors[i] = juror;
            panelOf[id][juror] = i < PANEL_SIZE ? 1 : 2;
        }
        drawn[id] = jurors;
        emit JurorsDrawn(id, jurors);
    }
}
