// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

import {Attestation, ReviewResolver} from "../src/ReviewResolver.sol";

/// @dev The two forge cheatcodes used here: sign with a test key, and the address of that key.
interface Vm {
    function sign(uint256 privateKey, bytes32 digest) external pure returns (uint8 v, bytes32 r, bytes32 s);
    function addr(uint256 privateKey) external pure returns (address);
}

/// @dev Stands in for EAS: the only caller the resolver listens to, and where it reads a review back from.
contract MockEAS {
    mapping(bytes32 => Attestation) private stored;

    function attest(ReviewResolver r, Attestation calldata a) external payable returns (bool ok) {
        ok = r.attest{value: msg.value}(a);
        stored[a.uid] = a;
    }

    function multiAttest(ReviewResolver r, Attestation[] calldata list, uint256[] calldata values) external returns (bool ok) {
        ok = r.multiAttest(list, values);
        for (uint256 i = 0; i < list.length; ++i) {
            stored[list[i].uid] = list[i];
        }
    }

    function revoke(ReviewResolver r, Attestation calldata a) external returns (bool) {
        return r.revoke(a);
    }

    function multiRevoke(ReviewResolver r, Attestation[] calldata list, uint256[] calldata values) external returns (bool) {
        return r.multiRevoke(list, values);
    }

    function getAttestation(bytes32 uid) external view returns (Attestation memory) {
        return stored[uid];
    }
}

/// @dev Anyone who is neither EAS, the owner nor a gate.
contract Stranger {
    function attest(ReviewResolver r, Attestation calldata a) external returns (bool) {
        return r.attest(a);
    }

    function setGate(ReviewResolver r, address who) external {
        r.setGate(who, true);
    }

    function accept(ReviewResolver r) external {
        r.acceptOwnership();
    }

    function voidReview(ReviewResolver r, bytes32 ref) external {
        r.voidReview(ref);
    }
}

/// Each test is a way someone would try to get a review onto the chain that should not be there.
/// This test contract is the owner and a registered gate (so it can void); GATE_KEY is the gate that vouches.
contract ReviewResolverTest {
    Vm constant VM = Vm(address(uint160(uint256(keccak256("hevm cheat code")))));
    uint256 constant GATE_KEY = 0xA11CE;
    uint256 constant OTHER_KEY = 0xBADC0DE;
    MockEAS eas;
    ReviewResolver res;
    Stranger stranger;
    address constant SELLER = address(0x5E11E4);
    address constant PAYER = address(0xB0B);
    bytes32 constant REF = keccak256("flow-1");
    bytes32 constant PAYMENT_TX = keccak256("settlement tx");
    bytes32 constant REASON = keccak256("good work");

    function setUp() public {
        eas = new MockEAS();
        res = new ReviewResolver(address(eas), address(this), VM.addr(GATE_KEY));
        res.setGate(address(this), true);
        stranger = new Stranger();
    }

    /// A review whose voucher was signed by `key` for exactly these fields, on resolver `on`.
    function _signed(ReviewResolver on, uint256 key, bytes32 ref, address seller, address payer, uint8 score)
        internal
        view
        returns (bytes memory)
    {
        bytes32 digest = on.voucherDigest(ref, PAYMENT_TX, uint64(11155111), seller, payer, uint64(1_000_000), score, REASON);
        (uint8 v, bytes32 r, bytes32 s) = VM.sign(key, digest);
        return abi.encode(ref, PAYMENT_TX, uint64(11155111), seller, payer, uint64(1_000_000), score, REASON, r, s, v);
    }

    function _att(bytes32 ref, address seller, address payer, uint8 score) internal view returns (Attestation memory a) {
        a.uid = keccak256(abi.encode(ref, score, payer));
        a.schema = res.schemaUid();
        a.recipient = seller;
        a.attester = payer; // the buyer wrote it
        a.data = _signed(res, GATE_KEY, ref, seller, payer, score);
    }

    function _good() internal view returns (Attestation memory) {
        return _att(REF, SELLER, PAYER, 4);
    }

    function _rejected(Attestation memory a) internal returns (bool) {
        try eas.attest(res, a) returns (bool) {
            return false;
        } catch {
            return true;
        }
    }

    function testRecordsAReviewTheBuyerWroteAndTheGateVouchedFor() public {
        Attestation memory a = _good();
        require(eas.attest(res, a), "attest");
        require(res.reviewOf(REF) == a.uid, "uid stored");
        require(res.reviewCount(SELLER) == 1 && res.scoreSum(SELLER) == 4, "counts");
        require(res.averageTimes100(SELLER) == 400, "average");
        require(!res.isPayable(), "not payable");
    }

    function testOnlyEasMayCallTheResolver() public {
        Attestation memory a = _good();
        try stranger.attest(res, a) returns (bool) {
            revert("a direct call was accepted");
        } catch {}
        try res.attest(a) returns (bool) {
            revert("the owner calling directly was accepted");
        } catch {}
        require(res.reviewCount(SELLER) == 0, "nothing recorded");
    }

    function testTheMarketCannotWriteAReviewInTheBuyersName() public {
        // a real voucher, but the attestation comes from the gate (or anyone else), not from the payer it names
        Attestation memory a = _good();
        a.attester = VM.addr(GATE_KEY);
        require(_rejected(a), "the gate wrote a review for the buyer");
        a.attester = address(this);
        require(_rejected(a), "a registered gate contract wrote a review for the buyer");
        a.attester = address(stranger);
        require(_rejected(a), "a stranger wrote a review for the buyer");
        require(res.reviewCount(SELLER) == 0, "nothing recorded");
    }

    function testTheBuyerCannotWriteAReviewWithoutTheGate() public {
        Attestation memory a = _good();
        a.data = _signed(res, OTHER_KEY, REF, SELLER, PAYER, 4); // vouched for by a key nobody registered
        require(_rejected(a), "an unregistered voucher was accepted");
        a.data = _signed(res, uint256(uint160(PAYER)) + 1, REF, SELLER, PAYER, 4); // the buyer vouching for itself
        require(_rejected(a), "a self-made voucher was accepted");
        bytes memory noSig = abi.encode(REF, PAYMENT_TX, uint64(11155111), SELLER, PAYER, uint64(1_000_000), uint8(4), REASON, bytes32(0), bytes32(0), uint8(0));
        a.data = noSig;
        require(_rejected(a), "a review with no voucher was accepted");
        require(res.reviewCount(SELLER) == 0, "nothing recorded");
    }

    function testAGateCannotVouchForItsOwnReview() public {
        // one key as both the market's gate and the buyer: registered, signed correctly on both sides, still refused
        address gate = VM.addr(GATE_KEY);
        Attestation memory a = _att(REF, SELLER, gate, 5);
        require(a.attester == gate, "the gate is the attester and the payer");
        require(_rejected(a), "a gate vouched for a review it wrote itself");
        // another registered gate may vouch for that wallet's payment
        res.setGate(VM.addr(OTHER_KEY), true);
        a.data = _signed(res, OTHER_KEY, REF, SELLER, gate, 5);
        require(eas.attest(res, a), "vouched for by a different gate");
    }

    function testAVoucherCoversEveryFieldOfTheReview() public {
        (uint8 v, bytes32 r, bytes32 s) =
            VM.sign(GATE_KEY, res.voucherDigest(REF, PAYMENT_TX, uint64(11155111), SELLER, PAYER, uint64(1_000_000), 2, REASON));
        Attestation memory a = _good();
        // the gate vouched for 2 stars; the buyer sends 5
        a.data = abi.encode(REF, PAYMENT_TX, uint64(11155111), SELLER, PAYER, uint64(1_000_000), uint8(5), REASON, r, s, v);
        require(_rejected(a), "score changed after the voucher");
        // another payment, seller, payer, amount, settlement or text under the same voucher
        a.data = abi.encode(keccak256("flow-2"), PAYMENT_TX, uint64(11155111), SELLER, PAYER, uint64(1_000_000), uint8(2), REASON, r, s, v);
        require(_rejected(a), "voucher moved to another payment");
        a.data = abi.encode(REF, PAYMENT_TX, uint64(11155111), address(0x0DD), PAYER, uint64(1_000_000), uint8(2), REASON, r, s, v);
        a.recipient = address(0x0DD);
        require(_rejected(a), "voucher moved to another seller");
        a.recipient = SELLER;
        a.data = abi.encode(REF, PAYMENT_TX, uint64(11155111), SELLER, address(0xE7E), uint64(1_000_000), uint8(2), REASON, r, s, v);
        a.attester = address(0xE7E);
        require(_rejected(a), "voucher moved to another payer");
        a.attester = PAYER;
        a.data = abi.encode(REF, PAYMENT_TX, uint64(11155111), SELLER, PAYER, uint64(9_000_000), uint8(2), REASON, r, s, v);
        require(_rejected(a), "amount changed after the voucher");
        a.data = abi.encode(REF, keccak256("another tx"), uint64(11155111), SELLER, PAYER, uint64(1_000_000), uint8(2), REASON, r, s, v);
        require(_rejected(a), "settlement transaction changed after the voucher");
        a.data = abi.encode(REF, PAYMENT_TX, uint64(1), SELLER, PAYER, uint64(1_000_000), uint8(2), REASON, r, s, v);
        require(_rejected(a), "settlement chain changed after the voucher");
        a.data = abi.encode(REF, PAYMENT_TX, uint64(11155111), SELLER, PAYER, uint64(1_000_000), uint8(2), keccak256("other text"), r, s, v);
        require(_rejected(a), "text changed after the voucher");
        // and unchanged it is accepted
        a.data = abi.encode(REF, PAYMENT_TX, uint64(11155111), SELLER, PAYER, uint64(1_000_000), uint8(2), REASON, r, s, v);
        require(eas.attest(res, a), "the review the gate vouched for");
    }

    function testAVoucherWorksOnlyOnTheResolverItWasSignedFor() public {
        ReviewResolver other = new ReviewResolver(address(eas), address(this), VM.addr(GATE_KEY)); // same gate key
        Attestation memory a = _good();
        a.schema = other.schemaUid();
        try eas.attest(other, a) returns (bool) {
            revert("a voucher for one resolver counted on another");
        } catch {}
        a.data = _signed(other, GATE_KEY, REF, SELLER, PAYER, 4);
        require(eas.attest(other, a), "its own voucher");
    }

    function testOnlyTheLowSFormOfAVoucherSignatureIsTaken() public {
        bytes32 digest = res.voucherDigest(REF, PAYMENT_TX, uint64(11155111), SELLER, PAYER, uint64(1_000_000), 4, REASON);
        (uint8 v, bytes32 r, bytes32 s) = VM.sign(GATE_KEY, digest);
        uint256 n = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141;
        Attestation memory a = _good();
        // the twin signature (n - s, other v) recovers to the same key but is not accepted
        a.data = abi.encode(REF, PAYMENT_TX, uint64(11155111), SELLER, PAYER, uint64(1_000_000), uint8(4), REASON, r, bytes32(n - uint256(s)), v == 27 ? uint8(28) : uint8(27));
        require(_rejected(a), "high-s signature");
        a.data = abi.encode(REF, PAYMENT_TX, uint64(11155111), SELLER, PAYER, uint64(1_000_000), uint8(4), REASON, r, s, uint8(v - 27));
        require(_rejected(a), "v of 0 or 1");
    }

    function testOnePaymentOneReview() public {
        require(eas.attest(res, _good()), "first");
        require(_rejected(_att(REF, SELLER, PAYER, 5)), "second review of the same payment");
        require(res.reviewCount(SELLER) == 1, "still one");
    }

    function testScoreMustBeOneToFive() public {
        require(_rejected(_att(REF, SELLER, PAYER, 0)), "score 0");
        require(_rejected(_att(REF, SELLER, PAYER, 6)), "score 6");
        require(res.reviewCount(SELLER) == 0, "nothing recorded");
    }

    function testSellerCannotBeItsOwnPayer() public {
        require(_rejected(_att(REF, SELLER, SELLER, 5)), "self review");
    }

    function testRecipientMustBeTheSeller() public {
        Attestation memory a = _good();
        a.recipient = address(0xDEAD);
        require(_rejected(a), "recipient is not the seller");
    }

    function testMalformedDataIsRejected() public {
        Attestation memory a = _good();
        bytes memory full = a.data;
        a.data = hex"00";
        require(_rejected(a), "short data");
        a.data = abi.encodePacked(full, bytes32(0));
        require(_rejected(a), "trailing bytes");
        // the version 1 layout: eight fields and no voucher
        a.data = abi.encode(REF, PAYMENT_TX, uint64(11155111), SELLER, PAYER, uint64(1_000_000), uint8(4), REASON);
        require(_rejected(a), "a review without the voucher fields");
        a.data = _signed(res, GATE_KEY, bytes32(0), SELLER, PAYER, 4);
        require(_rejected(a), "empty payment reference");
        a.data = _signed(res, GATE_KEY, REF, address(0), PAYER, 4);
        a.recipient = address(0);
        require(_rejected(a), "zero seller");
    }

    function testReviewMustPointAtARealPayment() public {
        Attestation memory a = _good();
        bytes32 r;
        bytes32 s;
        uint8 v;
        (v, r, s) = VM.sign(GATE_KEY, res.voucherDigest(REF, bytes32(0), uint64(11155111), SELLER, PAYER, uint64(1_000_000), 4, REASON));
        a.data = abi.encode(REF, bytes32(0), uint64(11155111), SELLER, PAYER, uint64(1_000_000), uint8(4), REASON, r, s, v);
        require(_rejected(a), "no settlement transaction");
        (v, r, s) = VM.sign(GATE_KEY, res.voucherDigest(REF, PAYMENT_TX, uint64(0), SELLER, PAYER, uint64(1_000_000), 4, REASON));
        a.data = abi.encode(REF, PAYMENT_TX, uint64(0), SELLER, PAYER, uint64(1_000_000), uint8(4), REASON, r, s, v);
        require(_rejected(a), "no chain id");
        (v, r, s) = VM.sign(GATE_KEY, res.voucherDigest(REF, PAYMENT_TX, uint64(11155111), SELLER, PAYER, uint64(0), 4, REASON));
        a.data = abi.encode(REF, PAYMENT_TX, uint64(11155111), SELLER, PAYER, uint64(0), uint8(4), REASON, r, s, v);
        require(_rejected(a), "payment of nothing");
        require(res.reviewCount(SELLER) == 0, "nothing recorded");
    }

    function testNoEtherIsAccepted() public {
        Attestation memory a = _good();
        try eas.attest{value: 1}(res, a) returns (bool) {
            revert("value accepted");
        } catch {}
        (bool sent,) = address(res).call{value: 1}("");
        require(!sent, "plain transfer accepted");
    }

    function testAGateCanVoidAReviewButThePaymentStaysUsed() public {
        Attestation memory a = _good();
        eas.attest(res, a);
        eas.attest(res, _att(keccak256("flow-2"), SELLER, PAYER, 2));
        res.voidReview(REF);
        require(res.reviewCount(SELLER) == 1 && res.scoreSum(SELLER) == 2, "one review left");
        require(res.reviewOf(REF) == res.VOIDED(), "marked voided");
        require(_rejected(_att(REF, SELLER, PAYER, 5)), "reviewed again after a void");
        try res.voidReview(REF) {
            revert("voided twice");
        } catch {}
        require(res.reviewCount(SELLER) == 1 && res.scoreSum(SELLER) == 2, "counted once");
    }

    function testAGateCanCloseAPaymentBeforeAVoucherThatIsOutIsUsed() public {
        // the market vouched, then withdrew the review before anything reached the chain
        Attestation memory a = _att(keccak256("flow-3"), SELLER, PAYER, 5);
        res.voidReview(keccak256("flow-3"));
        require(_rejected(a), "a voucher was used after the market closed its payment");
        require(res.reviewCount(SELLER) == 0 && res.scoreSum(SELLER) == 0, "nothing counted, nothing subtracted");
        try res.voidReview(keccak256("flow-3")) {
            revert("closed twice");
        } catch {}
        try res.voidReview(bytes32(0)) {
            revert("closed the empty reference");
        } catch {}
    }

    function testOnlyAGateCanVoid() public {
        eas.attest(res, _good());
        try stranger.voidReview(res, REF) {
            revert("a stranger voided a review");
        } catch {}
        res.setGate(address(this), false); // this contract is still the owner, no longer a gate
        try res.voidReview(REF) {
            revert("the owner voided a review without being a gate");
        } catch {}
        require(res.reviewCount(SELLER) == 1 && res.reviewOf(REF) != res.VOIDED(), "the review stands");
    }

    function testAReviewIsNeverRevokedThroughEas() public {
        Attestation memory a = _good();
        eas.attest(res, a);
        try eas.revoke(res, a) returns (bool) {
            revert("revoked");
        } catch {}
        Attestation[] memory batch = new Attestation[](1);
        batch[0] = a;
        try eas.multiRevoke(res, batch, new uint256[](1)) returns (bool) {
            revert("revoked in a batch");
        } catch {}
        require(res.reviewCount(SELLER) == 1 && res.reviewOf(REF) == a.uid, "the review stands");
    }

    function testARemovedGatesVouchersStopCounting() public {
        Attestation memory a = _good();
        res.setGate(VM.addr(GATE_KEY), false);
        require(_rejected(a), "a voucher from a removed gate was accepted");
        res.setGate(VM.addr(GATE_KEY), true);
        require(eas.attest(res, a), "accepted once the gate is back");
    }

    function testBatchWithARepeatedPaymentIsRejectedWhole() public {
        Attestation[] memory batch = new Attestation[](2);
        batch[0] = _good();
        batch[1] = _att(REF, SELLER, PAYER, 5);
        uint256[] memory values = new uint256[](2);
        try eas.multiAttest(res, batch, values) returns (bool) {
            revert("batch with a duplicate accepted");
        } catch {}
        require(res.reviewCount(SELLER) == 0, "nothing recorded");
        batch[1] = _att(keccak256("flow-2"), SELLER, PAYER, 5);
        require(eas.multiAttest(res, batch, values), "two different payments");
        require(res.reviewCount(SELLER) == 2 && res.scoreSum(SELLER) == 9, "both counted");
    }

    function testOnlyThisResolversOwnSchemaCounts() public {
        // someone registers another schema that names this resolver: EAS would call it with that schema's uid
        Attestation memory a = _good();
        a.schema = keccak256("somebody else's schema");
        require(_rejected(a), "a review under another schema was counted");
        a.schema = bytes32(0);
        require(_rejected(a), "a review with no schema was counted");
    }

    function testReviewsDoNotExpireAndAreNotRevocable() public {
        Attestation memory a = _good();
        a.revocable = true;
        require(_rejected(a), "a revocable review was counted");
        a.revocable = false;
        a.expirationTime = uint64(block.timestamp + 1 days);
        require(_rejected(a), "a review with an expiry was counted");
        require(res.schemaUid() == keccak256(abi.encodePacked(res.SCHEMA(), address(res), false)), "schema uid is the non-revocable one");
    }

    function testOnlyTheOwnerManagesGates() public {
        try stranger.setGate(res, address(stranger)) {
            revert("a stranger registered a gate");
        } catch {}
        try res.setGate(address(0), true) {
            revert("zero address registered");
        } catch {}
        res.setGate(VM.addr(OTHER_KEY), true);
        Attestation memory a = _good();
        a.data = _signed(res, OTHER_KEY, REF, SELLER, PAYER, 4);
        require(eas.attest(res, a), "a newly registered gate can vouch");
    }

    function testOwnershipMovesInTwoSteps() public {
        res.transferOwnership(address(stranger));
        require(res.owner() == address(this), "not moved until accepted");
        try res.acceptOwnership() {
            revert("the old owner accepted");
        } catch {}
        stranger.accept(res);
        require(res.owner() == address(stranger), "moved");
        try res.setGate(address(0x1234), true) {
            revert("the old owner still manages gates");
        } catch {}
    }
}
