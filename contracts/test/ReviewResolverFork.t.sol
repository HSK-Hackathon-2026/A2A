// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

import {Attestation, ReviewResolver} from "../src/ReviewResolver.sol";

struct AttestationRequestData {
    address recipient;
    uint64 expirationTime;
    bool revocable;
    bytes32 refUID;
    bytes data;
    uint256 value;
}

struct AttestationRequest {
    bytes32 schema;
    AttestationRequestData data;
}

struct Signature {
    uint8 v;
    bytes32 r;
    bytes32 s;
}

struct DelegatedAttestationRequest {
    bytes32 schema;
    AttestationRequestData data;
    Signature signature;
    address attester;
    uint64 deadline;
}

struct RevocationRequestData {
    bytes32 uid;
    uint256 value;
}

struct RevocationRequest {
    bytes32 schema;
    RevocationRequestData data;
}

interface ISchemaRegistry {
    function register(string calldata schema, address resolver, bool revocable) external returns (bytes32);
}

interface IEAS {
    function attest(AttestationRequest calldata request) external payable returns (bytes32);
    function attestByDelegation(DelegatedAttestationRequest calldata request) external payable returns (bytes32);
    function revoke(RevocationRequest calldata request) external payable;
    function getAttestation(bytes32 uid) external view returns (Attestation memory);
    function getNonce(address account) external view returns (uint256);
    function getDomainSeparator() external view returns (bytes32);
    function getAttestTypeHash() external view returns (bytes32);
}

interface Vm {
    function skip(bool) external; // report a test as skipped instead of passing it without running it
    function sign(uint256 privateKey, bytes32 digest) external pure returns (uint8 v, bytes32 r, bytes32 s);
    function addr(uint256 privateKey) external pure returns (address);
    function prank(address) external; // the next call comes from this address
}

/// Against the EAS that is actually deployed on HashKey Chain. Run with a fork:
///   forge test --match-contract Fork --fork-url https://testnet.hsk.xyz -j 1    (or https://mainnet.hsk.xyz)
/// One test at a time (-j 1): the public nodes drop requests when the tests ask in parallel, and a state read
/// that fails shows up as a revert that has nothing to do with the contract.
/// Without a fork there is no EAS at the predeploy address and every test is reported as skipped.
/// This test contract is the owner, a gate (so it can void) and the one that carries signed reviews to EAS.
contract ReviewResolverForkTest {
    ISchemaRegistry constant REGISTRY = ISchemaRegistry(0x4200000000000000000000000000000000000020);
    IEAS constant EAS = IEAS(0x4200000000000000000000000000000000000021);
    Vm constant VM = Vm(address(uint160(uint256(keccak256("hevm cheat code")))));
    uint256 constant GATE_KEY = 0xA11CE;
    uint256 constant PAYER_KEY = 0xB0B0B0;
    uint256 constant OTHER_KEY = 0xBADC0DE;
    address constant SELLER = address(0x5E11E4);
    bytes32 constant PAYMENT_TX = keccak256("settlement tx");
    bytes32 constant REASON = keccak256("good work");

    bool forked;
    ReviewResolver res;
    bytes32 schema;
    address payer;

    function setUp() public {
        forked = address(EAS).code.length > 0;
        if (!forked) return;
        payer = VM.addr(PAYER_KEY);
        res = new ReviewResolver(address(EAS), address(this), VM.addr(GATE_KEY));
        res.setGate(address(this), true);
        schema = REGISTRY.register(res.SCHEMA(), address(res), false);
    }

    /// Review data for `who` as payer, vouched for by `gateKey`.
    function _data(bytes32 ref, address who, uint8 score, uint256 gateKey) internal view returns (bytes memory) {
        ReviewResolver.Review memory rv;
        (rv.paymentRef, rv.paymentTx, rv.paymentChainId, rv.seller, rv.payer) = (ref, PAYMENT_TX, 11155111, SELLER, who);
        (rv.amountMicros, rv.score, rv.reasonHash) = (1_000_201, score, REASON);
        (rv.gateV, rv.gateR, rv.gateS) = VM.sign(gateKey, _voucher(rv));
        return abi.encode(rv); // all fields are static, so this is the eleven words in order
    }

    function _voucher(ReviewResolver.Review memory rv) internal view returns (bytes32) {
        return res.voucherDigest(
            rv.paymentRef, rv.paymentTx, rv.paymentChainId, rv.seller, rv.payer, rv.amountMicros, rv.score, rv.reasonHash
        );
    }

    function _body(bytes memory data) internal pure returns (AttestationRequestData memory) {
        return AttestationRequestData(SELLER, 0, false, bytes32(0), data, 0);
    }

    /// A delegated request for `data`, signed by `signerKey` and saying its attester is `attester`.
    function _signedBy(bytes memory data, uint256 signerKey, address attester)
        internal
        view
        returns (DelegatedAttestationRequest memory req)
    {
        req.schema = schema;
        req.data = _body(data);
        req.attester = attester;
        req.deadline = uint64(block.timestamp + 1 hours);
        (uint8 v, bytes32 r, bytes32 s) = VM.sign(signerKey, _easDigest(req));
        req.signature = Signature(v, r, s);
    }

    /// What EAS 1.3 asks the attester to sign (EIP-712, the Attest type).
    function _easDigest(DelegatedAttestationRequest memory req) internal view returns (bytes32) {
        AttestationRequestData memory d = req.data;
        bytes32 body = keccak256(
            abi.encode(
                EAS.getAttestTypeHash(), req.attester, req.schema, d.recipient, d.expirationTime, d.revocable, d.refUID,
                keccak256(d.data), d.value, EAS.getNonce(req.attester), req.deadline
            )
        );
        return keccak256(abi.encodePacked("\x19\x01", EAS.getDomainSeparator(), body));
    }

    function _carried(DelegatedAttestationRequest memory req) internal returns (bool) {
        try EAS.attestByDelegation(req) returns (bytes32) {
            return true;
        } catch {
            return false;
        }
    }

    function testForkSchemaUidIsWhatWeComputeOffChain() public {
        if (!forked) return VM.skip(true);
        require(schema == keccak256(abi.encodePacked(res.SCHEMA(), address(res), false)), "schema uid formula");
        require(schema == res.schemaUid(), "the resolver expects the uid the registry assigned");
    }

    function testForkTheBuyerSignsAndAnyoneCarriesItToTheChain() public {
        if (!forked) return VM.skip(true);
        bytes32 ref = keccak256("flow-fork-1");
        bytes32 uid = EAS.attestByDelegation(_signedBy(_data(ref, payer, 5, GATE_KEY), PAYER_KEY, payer));
        require(res.reviewOf(ref) == uid, "the resolver saw the uid EAS assigned");
        require(res.reviewCount(SELLER) == 1 && res.averageTimes100(SELLER) == 500, "counts");
        Attestation memory a = EAS.getAttestation(uid);
        require(a.attester == payer, "EAS names the buyer as the one who wrote it, not the carrier");
        require(a.recipient == SELLER && a.schema == schema && !a.revocable, "stored in EAS");
    }

    function testForkTheBuyerCanAlsoSendItItself() public {
        if (!forked) return VM.skip(true);
        bytes32 ref = keccak256("flow-fork-2");
        AttestationRequest memory req = AttestationRequest(schema, _body(_data(ref, payer, 3, GATE_KEY)));
        VM.prank(payer); // after the request is built: the prank covers the very next call only
        bytes32 uid = EAS.attest(req);
        require(res.reviewOf(ref) == uid && res.scoreSum(SELLER) == 3, "counted");
    }

    function testForkTheMarketAloneCannotWriteAReview() public {
        if (!forked) return VM.skip(true);
        bytes32 ref = keccak256("flow-fork-3");
        bytes memory data = _data(ref, payer, 5, GATE_KEY); // a real voucher for the buyer's payment
        // the gate sends it itself: the attester is then the gate, not the payer
        try EAS.attest(AttestationRequest(schema, _body(data))) returns (bytes32) {
            revert("a gate wrote a review in the buyer's name");
        } catch {}
        // the gate signs the delegated request and claims the buyer is its attester: EAS checks the signature
        require(!_carried(_signedBy(data, GATE_KEY, payer)), "a signature that is not the buyer's passed as the buyer's");
        // the gate signs as itself
        require(!_carried(_signedBy(data, GATE_KEY, VM.addr(GATE_KEY))), "the gate as attester of the buyer's review");
        require(res.reviewCount(SELLER) == 0 && res.reviewOf(ref) == bytes32(0), "nothing counted");
    }

    function testForkTheBuyerAloneCannotWriteAReview() public {
        if (!forked) return VM.skip(true);
        bytes32 ref = keccak256("flow-fork-4");
        require(!_carried(_signedBy(_data(ref, payer, 5, OTHER_KEY), PAYER_KEY, payer)), "voucher from an unregistered key");
        require(!_carried(_signedBy(_data(ref, payer, 5, PAYER_KEY), PAYER_KEY, payer)), "the buyer vouching for itself");
        AttestationRequest memory direct = AttestationRequest(schema, _body(_data(ref, payer, 5, PAYER_KEY)));
        VM.prank(payer);
        try EAS.attest(direct) returns (bytes32) {
            revert("the buyer sent a self-vouched review directly");
        } catch {}
        require(res.reviewCount(SELLER) == 0, "nothing counted");
    }

    function testForkWhatTheBuyerSignedCannotBeChangedOrUsedTwice() public {
        if (!forked) return VM.skip(true);
        bytes32 ref = keccak256("flow-fork-5");
        DelegatedAttestationRequest memory req = _signedBy(_data(ref, payer, 1, GATE_KEY), PAYER_KEY, payer);
        // the carrier swaps in five stars with a real voucher for five stars: the buyer's signature no longer fits
        DelegatedAttestationRequest memory swapped = req;
        bytes memory original = req.data.data;
        swapped.data.data = _data(ref, payer, 5, GATE_KEY);
        require(!_carried(swapped), "the score was changed after the buyer signed");
        req.data.data = original;
        require(_carried(req), "the review as signed");
        require(res.scoreSum(SELLER) == 1, "one star, as the buyer said");
        require(!_carried(req), "the same signed review carried twice");
        require(res.reviewCount(SELLER) == 1, "counted once");
    }

    function testForkRealEasRejectsWhatTheResolverRejects() public {
        if (!forked) return VM.skip(true);
        bytes32 ref = keccak256("flow-fork-6");
        require(_carried(_signedBy(_data(ref, payer, 4, GATE_KEY), PAYER_KEY, payer)), "first");
        require(!_carried(_signedBy(_data(ref, payer, 5, GATE_KEY), PAYER_KEY, payer)), "second review of one payment");
        require(!_carried(_signedBy(_data(keccak256("flow-fork-7"), payer, 6, GATE_KEY), PAYER_KEY, payer)), "score 6");
        // another schema with the same fields that names this resolver, and a review with an expiry
        bytes32 other = REGISTRY.register(res.SCHEMA(), address(res), true);
        bytes memory data = _data(keccak256("flow-fork-8"), payer, 5, GATE_KEY);
        VM.prank(payer);
        try EAS.attest(AttestationRequest(other, AttestationRequestData(SELLER, 0, true, bytes32(0), data, 0))) returns (bytes32) {
            revert("a review under another schema was counted");
        } catch {}
        VM.prank(payer);
        try EAS.attest(
            AttestationRequest(schema, AttestationRequestData(SELLER, uint64(block.timestamp + 1 days), false, bytes32(0), data, 0))
        ) returns (bytes32) {
            revert("an expiring review was counted");
        } catch {}
        require(res.reviewCount(SELLER) == 1 && res.scoreSum(SELLER) == 4, "only the first review stands");
    }

    function testForkAReviewCannotBeRevokedButAGateCanVoidIt() public {
        if (!forked) return VM.skip(true);
        bytes32 ref = keccak256("flow-fork-9");
        bytes32 uid = EAS.attestByDelegation(_signedBy(_data(ref, payer, 2, GATE_KEY), PAYER_KEY, payer));
        VM.prank(payer);
        try EAS.revoke(RevocationRequest(schema, RevocationRequestData(uid, 0))) {
            revert("the buyer revoked a review");
        } catch {}
        require(res.reviewCount(SELLER) == 1, "still counted");
        VM.prank(payer);
        try res.voidReview(ref) {
            revert("the buyer voided a review");
        } catch {}
        res.voidReview(ref); // this contract is a gate; the resolver reads seller and score back from the real EAS
        require(res.reviewCount(SELLER) == 0 && res.scoreSum(SELLER) == 0 && res.reviewOf(ref) == res.VOIDED(), "voided");
        require(EAS.getAttestation(uid).revocationTime == 0, "what the buyer said is still in EAS");
        require(!_carried(_signedBy(_data(ref, payer, 5, GATE_KEY), PAYER_KEY, payer)), "payment reviewed again after a void");
    }
}
